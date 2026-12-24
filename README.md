# MCP-PDB for Python coding agents

![Python](https://img.shields.io/badge/Python-3.10+-blue.svg)
![License](https://img.shields.io/badge/License-MIT-green.svg)

MCP-PDB lets an agent pause a Python program, inspect its state across
several calls and step through the code. It uses Python’s built-in debugger
through the Model Context Protocol (MCP). Inspired by [debug-gym](https://microsoft.github.io/debug-gym/).

Start with the test report. If it explains the failure, fix the code and rerun
the test. Use the debugger when the report shows a wrong result and you need
to inspect the inputs or follow a branch inside a function that already returned.

## ⚠️ Security Warning

This tool executes Python code through the debugger. Use in trusted environments only.

## Installation

### Codex or Claude Code with a local checkout

To use these tools before the next release, choose the
command for your client. Replace the example path with the absolute path
to this checkout. [uv](https://docs.astral.sh/uv/) runs the server from
that project and keeps the client’s working directory.

```bash
codex mcp add mcp-pdb -- uv run --project /path/to/mcp-pdb mcp-pdb
claude mcp add mcp-pdb -- uv run --project /path/to/mcp-pdb mcp-pdb
```

### Claude Code with the published package
```bash
# Install the MCP server
claude mcp add mcp-pdb -- uv run --with mcp-pdb mcp-pdb

# Alternative: Install with specific Python version
claude mcp add mcp-pdb -- uv run --python 3.13 --with mcp-pdb mcp-pdb

# Note: The -- separator is required for Claude Code CLI
```

### Windsurf
```json
{
  "mcpServers": {
    "mcp-pdb": {
      "command": "uv",
      "args": [
        "run",
        "--with",
        "mcp-pdb",
        "mcp-pdb"
      ]
    }
  }
}
```

## Debug one failing pytest case

Copy the test ID after `FAILED` from pytest’s report. Keep any class name
and parameter label. Use an absolute file path if the server started outside
the project. These are MCP tool calls.

```python
debug_failure("tests/test_cart.py::TestCart::test_price[two]")
run_until("src/cart.py", 12, condition="qty == 2", replay=True)
send_pdb_command("p (unit, qty)")     # Inspect inputs before line 12 runs.
end_debug()
```

`debug_failure` shows pytest's short traceback, surrounding source and up
to 24 locals from the paused frame. It previews simple values and summarizes
containers by size. Source, traceback and values can contain sensitive data.
Use `examine_variable` to inspect an object in more detail.

`run_until` sets a temporary breakpoint. Choose a line where the names in
the condition already exist. With `replay=True` it ends the local session and
reruns the test or script, including its side effects. Otherwise it continues
the paused process. An earlier stop cancels the temporary breakpoint.
Pytest replay can stop inside the test body and the functions it calls.
For fixture setup or teardown failures, inspect the original paused frame.
If a wait times out, use `get_output()` for PDB or `dap_command("wait")`
for debugpy. Use the absolute worker path for debugpy.

For a persistent breakpoint use `set_breakpoint`, then `restart_debug`. With saved
breakpoints, pytest pauses at the start of each selected test body, after
fixture setup. Clear the breakpoints to go back to stopping only on failure.
Use `args="--trace"` to step from test entry on the first run.

## Inspect a slow job without running it again

The three [example jobs](examples/pipelines.py) each aggregate 30 million
synthetic records, then fail on purpose. The load took about 13 seconds on
the test machine. No files or external services are needed for the data.
The examples are excluded from the default test run.

Start the MCP server from the checkout root. In each example, keep the
session open between questions. `replay=True` would rebuild the batch.

### Missing reservations

```python
debug_failure("examples/pipelines.py::test_ledger")
send_pdb_command("p (actual, expected)")  # How many units were reserved?
send_pdb_command("p sorted(stock)")       # Which warehouse is missing?
send_pdb_command("p sum(n for w, item, _, n in events if w == 'west' and item == 7)")
end_debug()
```

The stock table contains only east. The original events still show
46,864,248 units for item 7 in west. Compare how [the ledger](examples/ledger.py)
identifies requests with how it identifies stock.

### Overlapping events

```python
debug_failure("examples/pipelines.py::test_correlate")
send_pdb_command("p next(i for i, (a, b) in enumerate(zip(actual, expected)) if a != b)")
send_pdb_command("p (actual[13:15], expected[13:15])")
send_pdb_command("p sorted(row for row in rows if row[1] == 13)")
end_debug()
```

The two durations are 27 and 33 ticks. Both should be 30. Check which
open event [the matcher](examples/correlate.py) removes first.

### Missing sensor readings

```python
debug_failure("examples/pipelines.py::test_reading")
send_pdb_command("p (actual, expected)")
send_pdb_command("p next(i for i, (position, _) in enumerate(output) if i != position)")
send_pdb_command("p (samples[2040], samples[2048])")
end_debug()
```

The first missing sample is at index 2048. Device 0 went from sequence
255 to 0. Check how [the collector](examples/reading.py) calculates that distance.

For a terminal comparison, run `uv run pytest -q --pdb examples/pipelines.py::test_ledger`.
At the prompt, enter the same `p ...` commands and quit with `q`. Both ways
keep the failed process alive. After fixing a bug, run its test again without
`--pdb` to verify the repair.

## Available Tools

| Tool | Description |
|------|-------------|
| `debug_failure(file_path)` | Run pytest and inspect its first failure in one call |
| `run_until(file_path, line_number, condition, replay, timeout)` | Continue to a conditional stop in PDB or debugpy |
| `list_ray_workers()` | Find workers waiting for a debugger |
| `connect_ray(target, timeout)` | Attach by exact task name or full worker ID |
| `start_debug(file_path, use_pytest, args, caveman_mode)` | Debug a Python file or a pytest ID such as `tests/test_x.py::test_a` |
| `connect_dap(port, host, timeout)` | Attach to debugpy on a paused Ray worker or another Python process |
| `dap_command(action, expression, frame_id, timeout)` | Inspect a debugpy stack, evaluate expressions, step or continue |
| `connect_remote_debug(host, port, timeout, caveman_mode)` | Connect to a remote PDB session over TCP |
| `send_pdb_command(command, timeout)` | Send a command to the running PDB instance (local or remote) |
| `get_output(timeout)` | Wait for more output without sending a command (e.g. after a long `c`) |
| `interrupt()` | Pause a running local program, like Ctrl+C |
| `set_breakpoint(file_path, line_number, condition)` | Set a (optionally conditional) breakpoint |
| `clear_breakpoint(file_path, line_number)` | Clear the breakpoint(s) at a line |
| `list_breakpoints()` | List breakpoints in PDB and those tracked for restarts |
| `restart_debug()` | Restart/reconnect, restoring breakpoints and `caveman_mode` |
| `examine_variable(variable_name, include_attrs, max_chars)` | Type, length, value and attributes of an expression in one round-trip |
| `get_debug_status()` | Show the current state of the debugging session |
| `end_debug()` | Kill the local process group, quit remote PDB or detach from debugpy |

### How waiting works

Every command returns as soon as pdb prints its `(Pdb)` prompt, so ordinary
commands come back in milliseconds.  The `timeout` is only a ceiling (30 s for
commands that run code such as `c`/`r`/`unt`, 10 s otherwise).  If the program
is still running when it expires, you get the partial output plus a note; call
`get_output` to keep waiting or `interrupt` to pause it.  Output that arrives
between calls is never dropped — it is returned with the next response.

Breakpoints set with `set_breakpoint` *or* raw `b ...` commands are tracked
per project and restored (with their conditions) on `restart_debug` or the next
`start_debug` in the same project.  Tool results are capped at ~20k characters.

Set `MCP_PDB_LOG_LEVEL=DEBUG` for verbose server logs (written to stderr).

## Remote Debugging

Anyone who can connect to the debugger can run Python code. These sockets
have no authentication or encryption. Keep the listener on `127.0.0.1` and
use an SSH tunnel to debug another machine.

Connect to a Python process that exposes PDB over a TCP socket.  All existing
tools (`send_pdb_command`, `set_breakpoint`, `examine_variable`, etc.) work
identically once connected.

### rpdb — dual-session debugger (recommended)

`rpdb` is installed alongside `mcp-pdb` and is the easiest way to debug with
both a local terminal and the MCP agent simultaneously.

```
Terminal ──→ stdin ──→ PDB ──→ stdout ──→ Terminal
                            └──→ socket ──→ mcp-pdb
mcp-pdb  ──→ socket ──┘  (local stdin takes priority)
```

**Start a script under rpdb:**

```bash
REMOTE_PDB_PORT=4444 rpdb script.py [args]
REMOTE_PDB_PORT=4444 rpdb -m mymodule [args]
```

rpdb prints `waiting for mcp connection on 127.0.0.1:4444 ...` and blocks
until the MCP agent connects.  All normal pdb flags (`-c`, `--help`, etc.)
are supported.

**Then connect from Claude / the MCP agent:**

```
connect_remote_debug(host="127.0.0.1", port=4444)
```

All PDB output is now mirrored to both the terminal and the agent.  Commands
typed in the terminal take priority; the agent's commands are echoed to the
terminal so you can follow along.

**Environment variables:**

| Variable | Default | Description |
|----------|---------|-------------|
| `REMOTE_PDB_HOST` | `127.0.0.1` | Interface to listen on |
| `REMOTE_PDB_PORT` | `4444` | TCP port |
| `REMOTE_PDB_ACCEPT_TIMEOUT` | `600` | Seconds `rpdb` waits for a client. Set to 0 to wait indefinitely. |

**In-source one-liner** (correct frame, all locals visible):

```python
# Add at the line you want to break at:
from mcp_pdb.rpdb import set_trace; set_trace()
```

The process blocks here until the MCP agent (or any TCP client) connects.

**Zero-code-change with `breakpoint()`:**

```bash
PYTHONBREAKPOINT=mcp_pdb.rpdb.set_trace python script.py
```

**pytest with `--pdbcls`** (remote only, no local terminal):

```bash
pytest --pdb --pdbcls=mcp_pdb.rpdb:Debugger
```

### Debug a Ray task or actor with debugpy

Use [Ray's distributed debugger](https://docs.ray.io/en/latest/ray-observability/ray-distributed-debugger.html)
with `debugpy` installed in the worker environment. Keep the worker on a
trusted network. Anyone with access to its debugger port can run code.
For a remote worker, forward its port over SSH and connect to the local end.

Put `breakpoint()` in a task or actor method. For a crash, enable
`RAY_DEBUG_POST_MORTEM=1` on the workers before starting the job. On Python
3.13 we also needed `PYDEVD_USE_SYS_MONITORING=NO` to see the failed frame.
This example pauses at the exception.

```python
import ray

ray.init(runtime_env={"env_vars": {
    "RAY_DEBUG_POST_MORTEM": "1",
    "PYDEVD_USE_SYS_MONITORING": "NO",
}})

@ray.remote
def square(x):
    if x < 0:
        raise ValueError("negative input")
    return x * x

ray.get(square.remote(-4))
```

Leave other debugger clients disconnected. With the Ray dashboard running,
an agent can find the worker and attach by name.

```python
list_ray_workers()
connect_ray("square")
dap_command("locals")                     # x = -4
dap_command("evaluate", expression="x < 0")
end_debug()                               # Detach and let Ray report the failure.
```

If multiple workers match or the name hasn't appeared yet, pass the full
worker ID from `list_ray_workers()`. A worker can run several tasks at once.
Check the returned stack before stepping.

Discovery uses `http://127.0.0.1:8265` by default. Set `MCP_PDB_RAY_DASHBOARD`
in the MCP server environment to use a different trusted dashboard.
Only local dashboards can request the Ray token from the environment or
token file. When the dashboard is unavailable or the worker needs a tunnel,
use `connect_dap(port=58263)` with the actual local or forwarded port from
the worker's `Ray debugger is listening on` message.

At a live breakpoint use `next`, `stepIn`, `stepOut` or `continue` as the
action. If the worker keeps running, use `dap_command("wait")` for its next
stop. To inspect a caller, take its ID from `dap_command("stack")` and pass
`frame_id` to `locals` or `evaluate`. IDs apply only to the current stop.
Detach before switching workers. PDB commands and breakpoint tools apply
only to PDB sessions.

### Ray's legacy PDB mode

MCP-PDB works with [Ray's legacy PDB mode](https://docs.ray.io/en/latest/ray-observability/user-guides/debug-apps/ray-debugging.html).
Ray has deprecated this mode and its default debugger uses a different protocol.
Set `RAY_DEBUG=legacy` on the workers and put `breakpoint()` inside the task
or actor method. Run this example on the same machine as MCP-PDB.

```python
import ray

ray.init(runtime_env={"env_vars": {"RAY_DEBUG": "legacy"}})

@ray.remote
def square(x):
    breakpoint()
    return x * x

print(ray.get(square.remote(7)))
```

When the worker logs `RemotePdb session open at localhost:57255`, use the
port it printed in these MCP calls. Only one client can attach, so leave
`ray debug` closed.

```python
connect_remote_debug(host="127.0.0.1", port=57255)
send_pdb_command("p x")  # 7
send_pdb_command("c")    # Ray closes the connection and the task returns 49.
```

For the next stop, connect again using the new port in the worker log.

### Manual remote-pdb setup

If you need to attach to an already-running process without using `rpdb`:

**Option A – `remote-pdb` package**

```python
from remote_pdb import RemotePdb
RemotePdb("127.0.0.1", 4444).set_trace()
```

**Option B – stdlib only**

```python
import socket, pdb

srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 4444))
srv.listen(1)
conn, _ = srv.accept()   # blocks until MCP connects
f = conn.makefile("rw", encoding="utf-8", buffering=1)
pdb.Pdb(stdin=f, stdout=f).set_trace()
```

**Connect from Claude / the LLM:**

```
connect_remote_debug(host="127.0.0.1", port=4444)
```

`timeout` (default 30 s) controls how long to retry on `ConnectionRefused`—
useful when the remote process has not yet reached `set_trace()`.

`restart_debug()` reconnects to the same host/port.  `end_debug()` closes the
socket gracefully (sends `q` first).

## Common PDB Commands

| Command | Description |
|---------|-------------|
| `n` | Next line (step over) |
| `s` | Step into function |
| `c` | Continue execution |
| `r` | Return from current function |
| `p variable` | Print variable value |
| `pp variable` | Pretty print variable |
| `b file:line` | Set breakpoint |
| `cl num` | Clear breakpoint |
| `l` | List source code |
| `q` | Quit debugging |

## Features

- Project-aware debugging with automatic virtual environment detection
- Support for both direct Python debugging and pytest-based debugging
- Automatic breakpoint tracking (including conditions and breakpoints in other files) and restoration between sessions
- Works with UV package manager
- Variable inspection with type information and attribute listing, without polluting the debugged frame
- Prompt-driven I/O: no fixed sleeps, nothing lost on long-running commands

## Troubleshooting

### Claude Code Installation Issues

If you encounter an error like:
```
MCP server "mcp-pdb" Connection failed: spawn /Users/xxx/.local/bin/uv run --python 3.13 --with mcp-pdb mcp-pdb ENOENT
```

Make sure to include the `--` separator when using `claude mcp add`:
```bash
# ✅ Correct
claude mcp add mcp-pdb -- uv run --with mcp-pdb mcp-pdb

# ❌ Incorrect (missing --)
claude mcp add mcp-pdb uv run --with mcp-pdb mcp-pdb
```

To verify your installation:
```bash
# Check if mcp-pdb is listed
claude mcp list | grep mcp-pdb

# Check server status in Claude Code
# Type /mcp in Claude Code to see connection status
```

## License

MIT License - See LICENSE file for details.
