"""MCP server that drives the Python debugger (pdb) for an LLM agent.

Three transports are supported:

* **local** - ``start_debug`` launches ``python -m pdb`` / ``pytest --pdb`` as a
  subprocess and talks to it over stdin/stdout.
* **remote** - ``connect_remote_debug`` attaches to a pdb listening on a TCP
  socket (``rpdb``, ``remote_pdb.RemotePdb`` ...).
* **DAP** - ``connect_dap`` attaches to debugpy, including Ray workers.

IMPORTANT: this server speaks JSON-RPC over *stdout*.  Nothing in this module
may write to stdout - all diagnostics go through ``log`` (stderr).
"""

from __future__ import annotations

import atexit
import codecs
import contextlib
import functools
import logging
import os
import queue
import re
import select
import shlex
import shutil
import signal
import socket as socket_module
import subprocess
import sys
import threading
import time
import traceback
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING, Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mcp_pdb.dap import Action, DapSession, RequestError, ResponseTimeout
from mcp_pdb.ray_discovery import DEFAULT_ADDRESS, paused_workers, resolve_worker

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TypeVar

    _F = TypeVar("_F", bound=Callable[..., str])

log = logging.getLogger("mcp_pdb")

try:
    __version__ = version("mcp-pdb")
except PackageNotFoundError:  # running from a source tree without metadata
    __version__ = "0+unknown"

_INSTRUCTIONS = """\
Use pdb to inspect a live Python frame across calls.
For a failing pytest case, use debug_failure("tests/test_cart.py::test_total") for
the traceback, source and compact locals. Inspect with send_pdb_command("p total").
To replay up to a condition use run_until("cart.py", 12, "qty > 1", replay=True).
For a script, start_debug pauses before the first line. If still running, use get_output
or interrupt. For Ray use list_ray_workers, connect_ray by name or worker ID, then
dap_command. Call end_debug when finished.
"""

mcp = MCPServer("mcp-pdb", version=__version__, instructions=_INSTRUCTIONS)

# mcp >= 2 runs sync tools in worker threads, so concurrent tool calls could
# interleave on pdb's stdin.  Every tool holds this (re-entrant: restart_debug
# calls end_debug/start_debug) for its whole duration - except interrupt,
# which must be able to signal a program while a long `c` is waiting.
_session_lock = threading.RLock()

_READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, open_world_hint=False)
_SESSION = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
_ENDS_SESSION = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)


def _tool(annotations: ToolAnnotations, *, locked: bool = True) -> Callable[[_F], _F]:
    """Register an MCP tool: plain-text output, serialised on the session lock.

    structured_output=False because a ``-> str`` tool would otherwise also
    return its whole text a second time as ``structuredContent``.
    """

    def decorator(fn: _F) -> _F:
        if locked:

            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> str:
                with _session_lock:
                    return fn(*args, **kwargs)

            target: Any = wrapper
        else:
            target = fn
        mcp.tool(annotations=annotations, structured_output=False)(target)
        return fn  # direct (in-process) callers get the undecorated function

    return decorator

# --- Tunables ---------------------------------------------------------------

# Every wait returns as soon as pdb prints its prompt, so these are ceilings,
# not delays.
DEFAULT_TIMEOUT = 10.0  # ordinary commands (p, l, b, ...)
LONG_RUNNING_TIMEOUT = 30.0  # commands that run user code (c, r, unt, ...)
STARTUP_TIMEOUT = 60.0  # first prompt (uv may need to sync an env first)
MAX_OUTPUT_CHARS = 20_000  # per tool result; middle is elided beyond this

# Matches "(Pdb) " and nested-debugger prompts such as "((Pdb)) ".
_PROMPT_RE = re.compile(r"(?<!\()\(+Pdb\)+\s*$")
_PARTIAL_PROMPT_RE = re.compile(r"\((?:P|Pd|Pdb)?$")
_PROMPT_PREFIX_RE = re.compile(r"^\(+Pdb\)+ ")
_BP_SET_RE = re.compile(r"^(?:\(+Pdb\)+ )?Breakpoint (\d+) at (.+):(\d+)\s*$", re.M)
_BP_DEL_RE = re.compile(
    r"^(?:\(+Pdb\)+ )?Deleted breakpoint (\d+) at (.+):(\d+)\s*$", re.M
)

# Commands that resume user code and may take a while to return a prompt.
LONG_RUNNING_COMMANDS = frozenset(
    {"c", "cont", "continue", "r", "return", "unt", "until", "run", "restart"}
)
# Commands after which verbose mode appends the source window.
NAV_COMMANDS = frozenset(
    {
        "n", "next", "s", "step", "c", "cont", "continue", "r", "return",
        "unt", "until", "j", "jump",
    }
)  # fmt: skip

DAP_ACTIVE = "DAP session active. Use dap_command or end_debug first."
NO_SESSION_MSG = (
    "No active debugging session. Use start_debug or connect_remote_debug first."
)

# With breakpoints set, pdb's tracer stays active during `continue`, so the
# set_trace() inside its own SIGINT handler gets traced and the interrupt
# stops in debugger internals instead of user code (CPython 3.10-3.14).
# Marking those modules as skipped makes the stop land in the user's frame
# (and keeps `s` from stepping into them).  Sent once after startup.  The
# live debugger is found via gc rather than sys.gettrace(), because 3.14's
# default sys.monitoring backend installs no trace function.
_SKIP_MODULES = ("bdb", "pdb", "linecache", "contextlib")
_SKIP_INTERNALS_CMD = (
    f"!(lambda bdb, gc: [setattr(d, 'skip', set(d.skip or ()) | set({_SKIP_MODULES!r})) "
    "for d in gc.get_objects() if isinstance(d, bdb.Bdb)] and None)"
    "(__import__('bdb'), __import__('gc'))"
)

# --- Global session state ---------------------------------------------------
# Tool calls are serialised by _session_lock, so plain module globals are
# safe here.

pdb_process: subprocess.Popen[bytes] | None = None
pdb_output_queue: queue.Queue[str] = queue.Queue()
pdb_running = False
startup_pending = False
at_prompt = False  # True when the last read ended on a (Pdb) prompt
current_file: str | None = None  # absolute file path including any pytest selector
current_project_root: str | None = None
current_args = ""
pending_breakpoint_command = ""
run_until_bp: str | None = None
current_use_pytest = False
output_thread: threading.Thread | None = None
caveman_mode = False  # compact output when True
# Set by the reader thread when its stream hits EOF.  Replaced per session so
# a stale reader can never flag a newer session as closed.
stream_eof = threading.Event()

# Breakpoints tracked across restarts:
# {abs_file_path: {line: {"bp_number": str | None, "condition": str | None,
#                         "project_root": str | None}}}
breakpoints: dict[str, dict[int, dict[str, Any]]] = {}

dap: DapSession | None = None
_DAP_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError)

# Remote PDB session state
remote_socket: socket_module.socket | None = None
remote_mode = False
remote_host = ""
remote_port = 0
queued_prompts = 0  # earlier stops still owed when remote commands are queued


# --- Output plumbing --------------------------------------------------------


def _is_prompt(line: str) -> bool:
    return "Pdb" in line and bool(_PROMPT_RE.search(line))


def _pump_stream(
    recv: Callable[[], bytes],
    more_pending: Callable[[], bool] | None,
    output_queue: queue.Queue[str],
    eof_event: threading.Event | None,
    label: str,
) -> None:
    """Read chunks from ``recv`` and push decoded lines onto ``output_queue``.

    pdb's ``(Pdb) `` prompt has no trailing newline, so a line-based reader
    would sit on it until the *next* command produced output.  Instead,
    after splitting off complete lines, any residue is emitted immediately
    when it looks like a prompt, or when ``more_pending`` reports that no
    further bytes are arriving (e.g. an ``input()`` prompt from user code).
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""
    omitted = 0

    def emit(line: str) -> None:
        nonlocal omitted
        output_queue.put(_truncate(line.rstrip("\r"), omitted=omitted))
        omitted = 0

    try:
        while True:
            try:
                chunk = recv()
            except (OSError, ValueError) as e:
                log.debug("%s reader: read error: %s", label, e)
                break
            if not chunk:
                break
            parts = decoder.decode(chunk).split("\n")
            parts[0] = buf + parts[0]
            for line in parts[:-1]:
                emit(line)
            buf = parts[-1]
            # Bound work even for megabytes of output without a newline.
            if len(buf) > 2 * MAX_OUTPUT_CHARS:
                omitted += len(buf) - 2 * MAX_OUTPUT_CHARS
                buf = buf[:MAX_OUTPUT_CHARS] + buf[-MAX_OUTPUT_CHARS:]
            if not buf or decoder.getstate()[0]:
                continue
            if _is_prompt(buf) or (
                more_pending is not None
                and not more_pending()
                and not _PARTIAL_PROMPT_RE.search(buf)
            ):
                emit(buf)
                buf = ""
    except Exception:
        log.exception("%s reader: unexpected error", label)
    finally:
        buf += decoder.decode(b"", final=True)
        if buf:
            emit(buf)
        if eof_event is not None:
            eof_event.set()
        log.debug("%s reader thread finished.", label)


def read_pdb_output(
    process: subprocess.Popen[bytes],
    output_queue: queue.Queue[str],
    eof_event: threading.Event | None = None,
) -> None:
    """Reader thread for a local pdb subprocess."""
    stdout = process.stdout
    if stdout is None:
        if eof_event is not None:
            eof_event.set()
        return
    fd = stdout.fileno()

    def pipe_has_data() -> bool:
        return bool(select.select([fd], [], [], 0.05)[0])

    # select() does not support pipes on Windows; rely on prompt detection.
    more_pending = None if sys.platform == "win32" else pipe_has_data
    try:
        _pump_stream(
            lambda: os.read(fd, 4096), more_pending, output_queue, eof_event, "local"
        )
    finally:
        with contextlib.suppress(Exception):
            stdout.close()


def read_socket_output(
    sock: socket_module.socket,
    output_queue: queue.Queue[str],
    eof_event: threading.Event | None = None,
) -> None:
    """Reader thread for a remote pdb socket."""

    def more_pending() -> bool:
        return bool(select.select([sock], [], [], 0.05)[0])

    _pump_stream(lambda: sock.recv(4096), more_pending, output_queue, eof_event, "remote")


def _drain_queue() -> list[str]:
    lines: list[str] = []
    while True:
        try:
            lines.append(pdb_output_queue.get_nowait())
        except queue.Empty:
            return lines


def _response_prompt(line: str) -> bool:
    global queued_prompts
    # A queued command can follow the previous prompt in the same TCP read.
    while remote_mode and queued_prompts:
        prefix = _PROMPT_PREFIX_RE.match(line)
        if prefix:
            line = line[prefix.end():]
            queued_prompts -= 1
        else:
            if _is_prompt(line):
                queued_prompts -= 1
            return False
    return _is_prompt(line)


def _collect_output(timeout: float) -> tuple[list[str], bool]:
    """Collect queued lines until a prompt, EOF, or ``timeout`` seconds.

    Returns ``(lines, saw_prompt)``.
    """
    lines: list[str] = []
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or (stream_eof.is_set() and pdb_output_queue.empty()):
            return lines, False
        try:
            line = pdb_output_queue.get(timeout=min(remaining, 0.1))
        except queue.Empty:
            continue
        lines.append(line)
        if _response_prompt(line):
            return lines, True


def _format_output(lines: list[str]) -> str:
    """Join output lines; in caveman mode drop pdb prompts."""
    if not caveman_mode:
        return "\n".join(lines)
    cleaned = []
    for line in lines:
        if _PROMPT_RE.fullmatch(line.strip()):
            continue
        value = _PROMPT_PREFIX_RE.sub("", line, count=1)
        if not _PROMPT_RE.fullmatch(value):
            cleaned.append(value)
    return "\n".join(cleaned)


def get_pdb_output(timeout: float = 0.5) -> str:
    """Return output accumulated until the next prompt (or ``timeout``)."""
    global at_prompt
    lines, saw_prompt = _collect_output(timeout)
    if lines:
        at_prompt = saw_prompt
    return _format_output(lines)


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS, *, omitted: int = 0) -> str:
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    omitted += len(text) - head - tail
    # A long individual line may already have been shortened by the reader.
    for marker in re.finditer(r"\n\n\[\.\.\. (\d{1,18}) characters omitted \.\.\.\]\n\n", text[head:-tail]):
        omitted += int(marker[1]) - len(marker[0])
    return f"{text[:head]}\n\n[... {omitted} characters omitted ...]\n\n{text[-tail:]}"


def _command_word(command: str) -> str:
    parts = command.strip().split(maxsplit=1)
    return parts[0].lower() if parts else ""


# --- Session helpers --------------------------------------------------------


def _set_caveman(value: bool) -> None:
    global caveman_mode
    caveman_mode = bool(value)


def _is_local_process_alive() -> bool:
    return pdb_process is not None and pdb_process.poll() is None


def _is_remote_connected() -> bool:
    """True while the remote socket is open and its reader has not seen EOF."""
    return remote_socket is not None and not stream_eof.is_set()


def _no_pdb() -> str:
    return DAP_ACTIVE if dap else NO_SESSION_MSG


def _session_alive() -> bool:
    return _is_remote_connected() if remote_mode else _is_local_process_alive()


def _clear_remote_state() -> None:
    """Reset every remote_* global to the idle default.

    Invariant: if ``remote_socket is None`` then ``remote_mode is False``
    and host/port are empty - there is no valid intermediate state.
    """
    global remote_socket, remote_mode, remote_host, remote_port, queued_prompts, run_until_bp
    run_until_bp = None
    queued_prompts = 0
    remote_socket = None
    remote_mode = False
    remote_host = ""
    remote_port = 0


def _close_socket(sock: socket_module.socket) -> None:
    # shutdown() before close() so a reader blocked in recv()/select()
    # unblocks immediately on every POSIX implementation.
    with contextlib.suppress(OSError):
        sock.shutdown(socket_module.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


def _signal_group(proc: subprocess.Popen[bytes], sig: int) -> bool:
    """Send ``sig`` to the debuggee's process group. Returns False if gone."""
    try:
        if sys.platform == "win32":
            if sig == signal.SIGINT:
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            elif sig == signal.SIGTERM:
                proc.terminate()
            else:
                proc.kill()
        else:
            os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _relpath_for_pdb(abs_path: str) -> str:
    """Path to hand to pdb: relative to the project root when inside it."""
    if current_project_root:
        try:
            rel = os.path.relpath(abs_path, current_project_root)
        except ValueError:  # different drive on Windows
            return abs_path
        if not rel.startswith(".."):
            return rel
    return abs_path


def _sync_breakpoints(output: str, command: str = "") -> None:
    """Mirror pdb's own breakpoint confirmations into ``breakpoints``.

    This catches breakpoints set or cleared through raw ``send_pdb_command``
    calls too, so restarts restore everything pdb knew about.  Remote
    sessions are skipped: their paths live on another machine/process.
    """
    if remote_mode:
        return
    if _command_word(command) == "tbreak" and ";;" not in command:
        return  # Temporary stops must never become permanent on restart.
    commands = command.split(";;")
    if _command_word(command) == "condition":
        args = commands[0].split(maxsplit=2)
        if len(args) >= 2 and (
            f"New condition set for breakpoint {args[1]}." in output
            or f"Breakpoint {args[1]} is now unconditional." in output
        ):
            for file_bps in breakpoints.values():
                for entry in file_bps.values():
                    if entry.get("project_root") == current_project_root and entry.get("bp_number") == args[1]:
                        entry["condition"] = args[2] if len(args) == 3 else None
    confirmations = _BP_SET_RE.findall(output)
    settings = [
        cmd.partition(",")[2].strip() or None
        for cmd in commands
        if _command_word(cmd) in {"b", "break", "tbreak"} and len(cmd.split()) > 1
    ]
    for index, (num, path, line) in enumerate(confirmations):
        entry = breakpoints.setdefault(os.path.abspath(path), {}).setdefault(
            int(line), {"condition": None}
        )
        # A failed command in a chain makes positional matching ambiguous.
        if len(settings) == len(confirmations):
            entry["condition"] = settings[index]
        entry["bp_number"] = num
        entry["project_root"] = current_project_root
    for num, path, line in _BP_DEL_RE.findall(output):
        file_bps = breakpoints.get(os.path.abspath(path), {})
        entry = file_bps.get(int(line))
        if entry is not None and entry.get("bp_number") in (num, None):
            del file_bps[int(line)]
            if not file_bps:
                breakpoints.pop(os.path.abspath(path), None)


def _format_tracked_breakpoints() -> list[str]:
    items = []
    for abs_path in sorted(breakpoints):
        for line_num in sorted(breakpoints[abs_path]):
            data = breakpoints[abs_path][line_num]
            item = f"{_relpath_for_pdb(abs_path)}:{line_num}"
            if data.get("bp_number"):
                item += f" (BP #{data['bp_number']})"
            if data.get("condition"):
                item += f" if {data['condition']}"
            items.append(item)
    return items


def _session_ended_notice() -> str:
    return "\n\n*** The debugging session has ended. ***"


def _finish_run_until(output: str) -> None:
    global run_until_bp
    if run_until_bp is None:
        return
    number, run_until_bp = run_until_bp, None
    # PDB deletes a tbreak on hit, but another breakpoint can stop us first.
    if not any(num == number for num, _, _ in _BP_DEL_RE.findall(output)):
        send_to_pdb(f"cl {number}")


def send_to_pdb(command: str, timeout: float | None = None) -> str:
    """Send a command to pdb (local or remote) and return its response.

    Waits until pdb prints its next prompt, the stream closes, or
    ``timeout`` seconds pass.  Output that arrived *between* commands (e.g.
    the tail of a long ``continue``) is returned first rather than dropped.
    """
    global pdb_running, at_prompt, queued_prompts, pending_breakpoint_command

    if not _session_alive():
        if pdb_running:
            pdb_running = False
            leftover = _truncate(_format_output(_drain_queue()))
            return f"The debugging session has ended.\nFinal output:\n{leftover}"
        return NO_SESSION_MSG

    pending = _drain_queue()
    if timeout is None:
        timeout = (
            LONG_RUNNING_TIMEOUT
            if _command_word(command) in LONG_RUNNING_COMMANDS
            else DEFAULT_TIMEOUT
        )

    rsock = remote_socket if remote_mode else None
    lproc = None if remote_mode else pdb_process
    try:
        data = (command + "\n").encode("utf-8")
        if rsock is not None:
            if not at_prompt and not any(_response_prompt(line) for line in pending):
                queued_prompts += 1
            rsock.sendall(data)
        else:
            assert lproc is not None  # guaranteed by _session_alive()
            if lproc.stdin is None:
                return "Error: PDB process stdin is not available."
            lproc.stdin.write(data)
            lproc.stdin.flush()
        at_prompt = False
        lines, saw_prompt = _collect_output(timeout)
    except OSError as e:
        log.warning("Error communicating with PDB: %s", e)
        pdb_running = False
        at_prompt = False
        if rsock is not None:
            _close_socket(rsock)
            _clear_remote_state()
        elif lproc is not None:
            _signal_group(lproc, signal.SIGTERM)
        leftover = _truncate(_format_output(pending + _drain_queue()))
        return (
            f"Error communicating with PDB: {e}\nFinal output:\n{leftover}"
            + _session_ended_notice()
        )

    at_prompt = saw_prompt
    if pending:
        _sync_breakpoints("\n".join(pending), pending_breakpoint_command)
    _sync_breakpoints("\n".join(lines), command)
    pending_breakpoint_command = ""
    if not saw_prompt and _command_word(command) in {"b", "break", "tbreak", "condition"}:
        pending_breakpoint_command = command

    output = _format_output(lines)
    pending_text = _format_output(pending).strip()
    if pending_text:
        output = (
            "[Output received since the previous command]\n"
            f"{pending_text}\n[Response]\n{output}"
        )

    if not _session_alive():
        # Give the reader a moment to deliver the process's last words.
        if not remote_mode and lproc is not None:
            with contextlib.suppress(subprocess.TimeoutExpired):
                lproc.wait(timeout=1.0)
        more, _ = _collect_output(0.5)
        if more:
            output += "\n" + _format_output(more)
        pdb_running = False
        return _truncate(output) + _session_ended_notice()

    if saw_prompt:
        _finish_run_until(output)
    else:
        output += (
            f"\n\n[No (Pdb) prompt after {timeout:g}s - the program is still "
            "running. Call get_output to wait for more output, or interrupt "
            "to pause it.]"
        )
    return _truncate(output)


# --- Environment discovery --------------------------------------------------


def find_project_root(start_path: str) -> str:
    """Find the nearest ancestor containing a project marker."""
    current_dir = os.path.abspath(start_path)
    root_indicators = [
        "pyproject.toml", ".git", "setup.py", "requirements.txt", "Pipfile",
        "poetry.lock",
    ]  # fmt: skip
    while current_dir and current_dir != os.path.dirname(current_dir):
        for indicator in root_indicators:
            if os.path.exists(os.path.join(current_dir, indicator)):
                log.info("Found project root indicator %r at %s", indicator, current_dir)
                return current_dir
        current_dir = os.path.dirname(current_dir)

    fallback_dir = os.path.abspath(start_path)
    log.info("No project root indicators found; using %s", fallback_dir)
    return fallback_dir


def _venv_python(venv_path: str) -> tuple[str, str]:
    if sys.platform == "win32":
        bin_dir = os.path.join(venv_path, "Scripts")
        return os.path.join(bin_dir, "python.exe"), bin_dir
    bin_dir = os.path.join(venv_path, "bin")
    return os.path.join(bin_dir, "python"), bin_dir


def find_venv_details(project_root: str) -> tuple[str | None, str | None]:
    """Return ``(python_exe, bin_dir)`` for the project's virtualenv, if any.

    Venv directories in the project (and its parent) are checked before
    VIRTUAL_ENV / CONDA_PREFIX, because when mcp-pdb itself runs under uv
    those variables describe mcp-pdb's environment, not the debuggee's.
    Returns ``(None, None)`` when nothing is found; the caller then falls
    back to the system interpreter.
    """
    common_venv_names = [".venv", "venv", "env", ".env", "virtualenv", ".virtualenv"]
    locations = [project_root]
    parent_dir = os.path.dirname(project_root)
    if parent_dir != project_root:
        locations.append(parent_dir)

    for location in locations:
        for name in common_venv_names:
            venv_path = os.path.join(location, name)
            if os.path.isdir(venv_path):
                python_exe, bin_dir = _venv_python(venv_path)
                if os.path.exists(python_exe):
                    log.info("Found virtual environment: %s", venv_path)
                    return python_exe, bin_dir

    venv_env = os.environ.get("VIRTUAL_ENV")
    if venv_env and os.path.isdir(venv_env):
        python_exe, bin_dir = _venv_python(venv_env)
        if os.path.exists(python_exe):
            log.info("Using VIRTUAL_ENV: %s", venv_env)
            return python_exe, bin_dir

    conda_prefix = os.environ.get("CONDA_PREFIX")
    if conda_prefix:
        if sys.platform == "win32":
            python_exe, bin_dir = os.path.join(conda_prefix, "python.exe"), conda_prefix
        else:
            bin_dir = os.path.join(conda_prefix, "bin")
            python_exe = os.path.join(bin_dir, "python")
        if os.path.exists(python_exe):
            log.info("Using CONDA_PREFIX: %s", conda_prefix)
            return python_exe, bin_dir

    log.info("No virtual environment found for %s", project_root)
    return None, None


def parse_arguments(args_str: str) -> list[str]:
    """Split a script/pytest argument string into argv items.

    The subprocess is launched with an argv list (no shell), so shell
    metacharacters such as ``|`` or ``>`` are passed through literally and
    are harmless; only quoting needs to be valid.
    """
    try:
        return shlex.split(args_str)
    except ValueError as e:
        raise ValueError(f"Error parsing arguments: {e}") from e


def _resolve_file(file_path: str) -> str | None:
    if not file_path:
        return None
    cwd = os.getcwd()
    candidates = [file_path]
    candidates += [os.path.join(cwd, d, file_path) for d in ("src", "tests", "lib")]
    for path in candidates:
        if os.path.exists(path):
            return os.path.abspath(path)
    return None


def _build_command(
    project_root: str, target: str, use_pytest: bool, parsed_args: list[str]
) -> tuple[list[str], dict[str, str]] | str:
    """Return ``(argv, env)`` for the debuggee, or an error message."""
    env = os.environ.copy()
    env["PYTHONUNBUFFERED"] = "1"  # see program output as it happens
    env["PYTHONIOENCODING"] = "utf-8"
    env.pop("PYTHONHOME", None)
    module = ["pytest", "--pdb", "-s", "--pdbcls=pdb:Pdb"] if use_pytest else ["pdb"]

    if shutil.which("uv") and os.path.exists(os.path.join(project_root, "pyproject.toml")):
        log.info("Using uv run in %s", project_root)
        env.pop("VIRTUAL_ENV", None)  # would point at mcp-pdb's own env
        return ["uv", "run", "--", "python", "-m", *module, target, *parsed_args], env

    venv_python, venv_bin = find_venv_details(project_root)
    if venv_python and venv_bin:
        log.info("Using venv Python: %s", venv_python)
        env["VIRTUAL_ENV"] = os.path.dirname(venv_bin)
        env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
        env["PYTHONPATH"] = f"{project_root}{os.pathsep}{env.get('PYTHONPATH', '')}"
        python_exe = venv_python
    else:
        log.warning("No uv project or venv detected; using system Python.")
        found = shutil.which("python3") or shutil.which("python") or sys.executable
        if not found:
            return "Error: Could not find a Python interpreter in PATH."
        python_exe = found

    return [python_exe, "-m", *module, target, *parsed_args], env


def _project_breakpoints() -> list[tuple[str, int, dict[str, Any]]]:
    return [
        (abs_path, line, data)
        for abs_path, lines in breakpoints.items()
        for line, data in lines.items()
        if data.get("project_root") in (None, current_project_root)
    ]


def _restore_breakpoints() -> str:
    """Re-send tracked breakpoints belonging to the current project."""
    todo = _project_breakpoints()
    if not todo:
        return ""
    out = ["--- Restoring Breakpoints ---"]
    for abs_path, line, data in sorted(todo, key=lambda t: (t[0], t[1])):
        target = f"{_relpath_for_pdb(abs_path)}:{line}"
        if not os.path.exists(abs_path):
            out.append(f"{target}: skipped (file no longer exists)")
            continue
        data["bp_number"] = None  # pdb numbers afresh in a new process
        cmd = f"b {target}" + (f", {data['condition']}" if data.get("condition") else "")
        response = _format_output(
            [ln for ln in send_to_pdb(cmd).splitlines() if not _is_prompt(ln)]
        ).strip()
        out.append(f"{target}: {response or '[no response]'}")
    return "\n".join(out)


def _finish_startup() -> str:
    """Initialize the first local prompt, including one received after a timeout."""
    global startup_pending
    startup_pending = False
    if not current_use_pytest:  # pytest turns SIGINT into its own pdb entry
        send_to_pdb(_SKIP_INTERNALS_CMD)
    return _restore_breakpoints()


# --- MCP tools --------------------------------------------------------------


# Keep automatic inspection bounded, even for objects with expensive or unsafe repr.
_LOCALS = """
import sys
exc = getattr(sys, 'last_exc', getattr(sys, 'last_value', None))
if exc is not None:
    print(type(exc).__name__)
print('Locals:')
shown = 0
for name, value in values.items():
    if not name.isidentifier() or name.startswith('__'):
        continue
    if shown == 24:
        print('... more locals omitted')
        break
    shown += 1
    t = type(value)
    if any(key in name.lower() for key in ('secret', 'token', 'password', 'passwd', 'key', 'credential', 'auth')):
        text = '<redacted>'
    elif t is str or t is bytes:
        text = repr(value[:120]) + ('...' if len(value) > 120 else '')
    elif t is int and value.bit_length() > 512:
        text = '<large int>'
    elif t is int or t is float or t is bool or value is None:
        text = repr(value)
    elif t is list or t is tuple or t is dict or t is set:
        text = f'<{t.__name__} len={len(value)}>'
    else:
        text = '<object>'
    print(name, '=', text)
"""


@_tool(_SESSION)
def debug_failure(file_path: str) -> str:
    """Run a pytest file or exact test ID, show the failure, source and compact locals.

    Leaves the debugger paused for follow-ups. Use only on trusted tests. Local
    values and the traceback may contain private data.
    """
    if dap or (pdb_running and _session_alive()):
        return "A debugger is already active. Use end_debug first."
    result = start_debug(
        file_path, use_pytest=True, args="--tb=short --color=no", caveman_mode=True
    )
    if not pdb_running or not at_prompt:
        return result
    # pytest's short traceback already contains the user stack without runner internals.
    trace = re.search(r"^>+ traceback >+\n(.*?)^>+ entering PDB", result, re.M | re.S)
    summary = trace[1].strip() if trace else result
    source = send_to_pdb("l .")
    if not at_prompt:
        return _truncate(f"{summary}\n{source}")
    values = send_to_pdb(
        f"!__import__('builtins').exec({_LOCALS!r}, {{'values': __import__('builtins').locals()}})"
    )
    return _truncate(f"{_truncate(summary, 6000)}\n{_truncate(source, 3000)}\n{values}")


@_tool(_SESSION)
def start_debug(
    file_path: str, use_pytest: bool = False, args: str = "", caveman_mode: bool = False
) -> str:
    """Pause a Python script at entry or a pytest case at its failure.

    Args:
        file_path: Python path or exact pytest ID such as tests/test_x.py::TestX::test_a[case].
            A :: selector automatically enables pytest. Use an absolute path outside the server cwd.
        use_pytest: Run a whole file under pytest --pdb. Pass args="--trace" to step from test entry.
        args: Shell-quoted script or pytest arguments, e.g. '-k "test_a or test_b" -x'.
        caveman_mode: Compact output. Omit prompts, pytest header, source windows
            and automatic attribute listings. Preserved on restart.
    """
    return _start_debug(file_path, use_pytest, args, caveman_mode, restarting=False)


def _start_debug(
    file_path: str,
    use_pytest: bool,
    args: str,
    caveman_mode: bool,
    *,
    restarting: bool,
    trace: bool = False,
) -> str:
    global pdb_process, pdb_running, at_prompt, current_file, current_project_root, startup_pending
    global output_thread, current_args, current_use_pytest, stream_eof, pdb_output_queue

    if dap:
        return DAP_ACTIVE
    if pdb_running and _session_alive():
        where = f"{remote_host}:{remote_port}" if remote_mode else current_file
        return f"Debugging session already running for {where}. Use restart_debug or end_debug first."
    if pdb_process is not None or remote_socket is not None:
        end_debug()
    pdb_running = False
    _set_caveman(caveman_mode)

    path, separator, selector = file_path.partition("::")
    if separator and not selector.strip():
        return "Error: missing pytest test name after ::."
    use_pytest = use_pytest or bool(separator)
    abs_file_path = _resolve_file(path)
    if not abs_file_path:
        return f"Error: File not found at '{file_path}' (checked as given, and under CWD, src/, tests/, lib/)."

    project_root = find_project_root(os.path.dirname(abs_file_path))
    try:
        parsed_args = parse_arguments(args)
    except ValueError as e:
        return f"Error in arguments: {e}"

    current_project_root = project_root
    current_file = abs_file_path + separator + selector
    current_args = args
    current_use_pytest = use_pytest
    target = _relpath_for_pdb(abs_file_path) + separator + selector
    replay = restarting and use_pytest and (trace or bool(_project_breakpoints()))
    if replay and "--trace" not in parsed_args:
        # Post-mortem debugging starts too late to hit the restored breakpoints.
        parsed_args.insert(0, "--trace")
    if use_pytest and caveman_mode:
        parsed_args.insert(0, "-q")

    built = _build_command(project_root, target, use_pytest, parsed_args)
    if isinstance(built, str):
        return built
    cmd, env = built
    cmd_str = " ".join(map(shlex.quote, cmd))
    log.info("Executing: %s (cwd=%s)", cmd_str, project_root)

    pdb_output_queue = queue.Queue()
    stream_eof = threading.Event()
    try:
        # Own process group: `uv run` spawns python as a grandchild, and
        # signalling the whole group is the only reliable way to interrupt
        # or kill the real debuggee.
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=project_root,
            env=env,
            bufsize=0,
            start_new_session=sys.platform != "win32",
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    except FileNotFoundError as e:
        return f"Error starting debugging session: command not found ({e.filename}). Command: {cmd_str}"
    except Exception as e:
        return f"Error starting debugging session: {e}\n{traceback.format_exc()}"
    pdb_process = proc

    output_thread = threading.Thread(
        target=read_pdb_output, args=(proc, pdb_output_queue, stream_eof), daemon=True
    )
    output_thread.start()
    pdb_running = True

    startup_pending = True
    lines, saw_prompt = _collect_output(STARTUP_TIMEOUT)
    at_prompt = saw_prompt
    initial_output = _format_output(lines)

    if not saw_prompt:
        if not _is_local_process_alive():
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1.0)
            rest = _format_output(_drain_queue())
            pdb_running = False
            hint = ""
            if use_pytest and proc.returncode == 0:
                return _truncate(
                    f"pytest finished successfully for {target}. No failure to debug.\n"
                    f"{initial_output}{rest}"
                )
            if use_pytest and "No module named pytest" in initial_output:
                hint = "\npytest is not installed in the target Python environment."
            return (
                f"Error: PDB process exited before reaching a prompt (code {proc.returncode}).\n"
                f"Command: {cmd_str}\nWorking dir: {project_root}\n"
                f"Output:\n---\n{_truncate(initial_output + rest)}\n---{hint}"
            )
        initial_output += (
            f"\n\n[Warning: no (Pdb) prompt within {STARTUP_TIMEOUT:g}s; the "
            "program is still running. Use get_output to wait for it.]"
        )

    restored = _finish_startup() if saw_prompt else ""
    if replay and saw_prompt and "PDB post_mortem" not in initial_output:
        restored += '\nUse send_pdb_command("c") to continue to the next breakpoint or test.'
    return _truncate(
        f"Debugging session started for {target} (in {project_root})\n\n"
        f"{initial_output}\n{restored}"
    ).rstrip()


@_tool(_READ_ONLY)
def list_ray_workers() -> str:
    """List Ray workers waiting for debugpy and their running task names.

    Uses MCP_PDB_RAY_DASHBOARD (default http://127.0.0.1:8265). Task names
    can lag. For concurrent actors the worker can have multiple running tasks.
    """
    try:
        workers = paused_workers(os.getenv("MCP_PDB_RAY_DASHBOARD", DEFAULT_ADDRESS))
    except ValueError as exc:
        return _truncate(f"Ray discovery failed: {exc}")
    if not workers:
        return "No Ray workers waiting for debugpy."
    return _truncate(
        "\n".join(
            f"{', '.join(w.task_names) or '(task unknown)'} | {w.worker_id} | {w.host}:{w.port}"
            for w in workers
        )
    )


@_tool(_SESSION)
def connect_ray(target: str, timeout: float = 5) -> str:
    """Attach by exact task name or full worker ID from list_ray_workers.

    Resolves the worker again before attaching. Use dap_command to inspect it
    and end_debug to detach. For a forwarded port use connect_dap instead.
    """
    if dap or (pdb_running and _session_alive()):
        return "A debugger is already active. Use end_debug first."
    try:
        workers = paused_workers(os.getenv("MCP_PDB_RAY_DASHBOARD", DEFAULT_ADDRESS))
        worker = resolve_worker(workers, target)
    except ValueError as exc:
        return _truncate(f"Ray discovery failed: {exc}")
    return connect_dap(worker.port, worker.host, timeout)


@_tool(_SESSION)
def connect_dap(port: int, host: str = "127.0.0.1", timeout: float = 5) -> str:
    """Attach to a trusted debugpy listener and wait up to timeout seconds for a stop.

    For Ray use the worker's "Ray debugger is listening on" address or a local
    tunnel to that port. Use dap_command for inspection and end_debug to detach.
    """
    global dap, current_file
    if dap or (pdb_running and _session_alive()):
        return "A debugger is already active. Use end_debug first."
    if not 1 <= port <= 65535 or not 0 <= timeout <= 300:
        return "Use a port from 1 to 65535 and timeout from 0 to 300 seconds."
    if pdb_process is not None or remote_socket is not None:
        end_debug()
    try:
        dap = DapSession(socket_module.create_connection((host, port), timeout=10))
        dap.attach()
    except (*_DAP_ERRORS, RequestError) as exc:
        if dap:
            dap.sock.close()
            dap = None
        return _truncate(f"Could not attach to debugpy at {host}:{port}: {exc}")
    current_file = None
    return dap_command("wait", timeout=timeout)


@_tool(_SESSION)
def dap_command(
    action: Action, expression: str = "", frame_id: int | None = None, timeout: float = 5
) -> str:
    """Control the attached debugpy worker. Use stack to see frame IDs.

    locals and evaluate use the top frame unless given frame_id. evaluate takes
    a Python expression and can run code. next, stepIn, stepOut, continue and
    wait return the next stop or running status after timeout seconds (0-300).
    For slow evaluations set timeout above the 10 second response limit.
    """
    if not 0 <= timeout <= 300:
        return "Use a timeout from 0 to 300 seconds."
    return _dap_result(action, lambda session: session.command(action, expression, frame_id, timeout))


def _dap_result(action: str, call: Callable[[DapSession], str]) -> str:
    global dap
    if not dap:
        return "Use connect_dap first."
    try:
        return _truncate(call(dap))
    except ResponseTimeout as exc:
        return f"{exc}. Still attached. The request may still complete."
    except RequestError as exc:
        return _truncate(f"Debugger rejected {action}: {exc}")
    except _DAP_ERRORS as exc:
        dap.sock.close()
        dap = None
        return _truncate(f"DAP session closed: {exc}")


@_tool(_SESSION)
def connect_remote_debug(
    host: str = "localhost", port: int = 4444, timeout: int = 30, caveman_mode: bool = False
) -> str:
    """Connect to a remote PDB session listening on a TCP socket.

    Success means "TCP connection established": the tool does not wait for
    a ``(Pdb)`` prompt, because with ``rpdb script.py`` the script only
    starts once the client connects.  Commands sent before the remote side
    reaches a prompt queue on the socket.

    Works with ``rpdb script.py`` (dual terminal + agent session),
    ``remote_pdb.RemotePdb().set_trace()`` and Ray workers using
    ``RAY_DEBUG=legacy``. For Ray, use the port in the worker's
    ``RemotePdb session open`` message at each stop. Continuing disconnects.

    Args:
        host: Hostname or IP of the remote pdb (default "localhost").
        port: TCP port the remote pdb listens on (default 4444).
        timeout: Seconds to keep retrying a refused connection (default 30;
                 0 for a single attempt).
        caveman_mode: Compact output mode; see start_debug.
    """
    global pdb_running, remote_socket, remote_mode, remote_host, remote_port, current_file
    global output_thread, stream_eof, at_prompt, pdb_output_queue

    if not 1 <= port <= 65535:
        return "Error: port must be between 1 and 65535."
    if dap:
        return DAP_ACTIVE
    if pdb_running and _session_alive():
        if remote_mode:
            return f"Already connected to remote PDB at {remote_host}:{remote_port}. Use end_debug first."
        return f"Local debugging session already running for {current_file}. Use end_debug first."
    if pdb_process is not None or remote_socket is not None:
        end_debug()
    pdb_running = False
    _set_caveman(caveman_mode)
    pdb_output_queue = queue.Queue()

    deadline = time.monotonic() + max(timeout, 0)
    last_error: OSError | None = None
    sock = None
    log.info("Connecting to remote PDB at %s:%s (timeout=%ss)", host, port, timeout)
    while True:
        remaining = deadline - time.monotonic()
        if last_error is not None and remaining <= 0:
            break
        try:
            attempt = min(5.0, remaining) if timeout > 0 else 5.0
            sock = socket_module.create_connection((host, port), timeout=attempt)
            break
        except OSError as e:
            last_error = e
            remaining = deadline - time.monotonic()
            if timeout == 0 or remaining <= 0:
                break
            time.sleep(min(1.0, remaining))

    if sock is None:
        return f"Failed to connect to {host}:{port} within {timeout}s. Last error: {last_error}"

    stream_eof = threading.Event()
    t = threading.Thread(
        target=read_socket_output, args=(sock, pdb_output_queue, stream_eof), daemon=True
    )
    try:
        sock.settimeout(None)
        t.start()
        # Best effort: a RemotePdb.set_trace() target is already at a prompt.
        lines, saw_prompt = _collect_output(0.3)
    except Exception as e:
        _close_socket(sock)
        return f"Error setting up remote connection: {e}\n{traceback.format_exc()}"

    if stream_eof.is_set():
        _close_socket(sock)
        output = _format_output(lines + _drain_queue())
        return f"Remote PDB at {host}:{port} closed during connection.\n{_truncate(output)}"

    # Commit state; pdb_running last so no tool sees a half-built session.
    current_file = None
    remote_socket = sock
    remote_mode = True
    remote_host = host
    remote_port = port
    output_thread = t
    at_prompt = saw_prompt
    pdb_running = True

    initial_output = _format_output(lines)
    if saw_prompt and not initial_output.strip():
        return f"Connected to remote PDB at {host}:{port}"
    if initial_output.strip():
        return f"Connected to remote PDB at {host}:{port}\n\nInitial output:\n{_truncate(initial_output)}"
    return (
        f"Connected to remote PDB at {host}:{port}\n\n"
        "(No prompt yet - the remote process has not reached a breakpoint. "
        "Commands sent via send_pdb_command will queue on the socket and be "
        "processed when PDB starts reading; get_output waits for the prompt.)"
    )


@_tool(_SESSION)
def send_pdb_command(command: str, timeout: float | None = None) -> str:
    """Send a command to the running PDB instance.

    Returns as soon as pdb shows its next prompt.  If the program is still
    running when the timeout expires, the partial output is returned with a
    note; call get_output to keep waiting, or interrupt to pause it.

    Examples:
        n (next), s (step into), c (continue), r (return), unt 42 (run to line 42)
        p expr, pp expr, w (stack), u / d (move up/down the stack)
        b 42, b file.py:42, b func, b 42, x > 3 (conditional), cl 3
        l / ll (list source), a (function args), q (quit)

    Breakpoints set or cleared here are tracked and restored on restart.

    Args:
        command: The PDB command string.
        timeout: Max seconds to wait for the prompt.  Default 30 for commands
                 that run code (c, r, unt, ...), 10 otherwise.
    """
    global pdb_running
    if not pdb_running:
        return _no_pdb()
    if "\n" in command.strip():
        return "Error: send one command per call (no newlines). Use ';;' to chain pdb commands."

    response = send_to_pdb(command, timeout)
    if not pdb_running:
        return f"Command output:\n{response}"

    if not caveman_mode and at_prompt and _command_word(command) in NAV_COMMANDS:
        context = send_to_pdb("l .")
        if pdb_running:
            response += f"\n\n-- Current location --\n{context}"
        else:
            response += f"\n\n-- Session ended after navigation --\n{context}"

    return f"Command output:\n{response}"


@_tool(_SESSION)
def get_output(timeout: float = 10.0) -> str:
    """Wait for more output from the debuggee without sending a command.

    Use after a command returned "still running", or for a remote session
    that has not reached a breakpoint yet.  Returns when pdb prints its
    prompt, the program exits, or ``timeout`` seconds pass.
    """
    global pdb_running, at_prompt
    if not pdb_running:
        return _no_pdb()
    if at_prompt and pdb_output_queue.empty() and _session_alive():
        return "[At (Pdb) prompt]"
    lines, saw_prompt = _collect_output(timeout)
    _sync_breakpoints("\n".join(lines), pending_breakpoint_command)
    if lines:
        at_prompt = saw_prompt
    output = _format_output(lines)
    if not _session_alive():
        output += "\n" + _format_output(_drain_queue())
        pdb_running = False
        return _truncate(output) + _session_ended_notice()
    if saw_prompt:
        _finish_run_until(output)
    if saw_prompt and startup_pending:
        output += "\n" + _finish_startup()
    if at_prompt:
        status = "[At (Pdb) prompt]"
    else:
        status = f"[Still running after {timeout:g}s - no prompt yet]"
    return _truncate(f"{output}\n{status}" if output.strip() else status)


@_tool(_SESSION, locked=False)
def interrupt() -> str:
    """Pause a running program (like pressing Ctrl+C) and return to the prompt.

    Local sessions only.  Under ``python -m pdb`` this stops at the line
    currently executing; under pytest it raises KeyboardInterrupt in the test.
    """
    if not pdb_running:
        return _no_pdb()
    if remote_mode:
        return "interrupt is not supported for remote sessions; press Ctrl+C in the remote process's terminal."
    if at_prompt:
        return "Already at the (Pdb) prompt; nothing to interrupt."
    proc = pdb_process
    if proc is None:
        return NO_SESSION_MSG
    if not _signal_group(proc, signal.SIGINT):
        return "Could not signal the debuggee (it may have exited)."
    # If another call (e.g. a long `c`) holds the session, it will receive
    # the "Program interrupted" output itself; don't race it for the queue.
    if not _session_lock.acquire(blocking=False):
        return "Sent interrupt. The in-flight command will return the new location."
    try:
        return "Sent interrupt.\n" + get_output(timeout=5.0)
    finally:
        _session_lock.release()


@_tool(_ENDS_SESSION)
def run_until(
    file_path: str, line_number: int, condition: str, replay: bool = False, timeout: float = 30
) -> str:
    """Continue to a temporary conditional breakpoint or an earlier debugger stop.

    Use a single Python condition evaluated before the line, e.g. "i == 99".
    replay=True ends and reruns the current local script or pytest case (including
    side effects). Pytest replay traces the test body and its calls only.
    Inspect fixture failures directly. Use absolute worker paths for debugpy. After timeout use
    get_output for PDB or dap_command("wait") for debugpy.
    """
    global run_until_bp
    condition = condition.strip()
    if not file_path or line_number < 1 or not 0 <= timeout <= 300:
        return "Provide a file, positive line number and timeout from 0 to 300 seconds."
    if any(c in field for field in (file_path, condition) for c in ("\r", "\n", ";;", "\0")):
        return "Use a single line without PDB command separators."
    try:
        compile(condition, "<condition>", "eval")
    except (SyntaxError, ValueError) as exc:
        return f"Invalid condition: {exc}"
    if replay and (dap or remote_mode):
        return "Replay is only available in a local session."
    if dap:
        return _dap_result(
            "run_until",
            lambda session: session.run_until(file_path, line_number, condition, timeout),
        )
    if not pdb_running:
        return NO_SESSION_MSG
    if not at_prompt:
        return "Wait for a PDB prompt with get_output before using run_until."
    if not remote_mode:
        path = os.path.abspath(os.path.join(current_project_root or os.getcwd(), file_path))
        if not os.path.isfile(path):
            return f"File not found: {path}"
        file_path = _relpath_for_pdb(path)
    if replay and current_file:
        keep_caveman = caveman_mode
        end_debug()
        result = _start_debug(
            current_file,
            current_use_pytest,
            current_args,
            keep_caveman,
            restarting=True,
            trace=True,
        )
        if not at_prompt:
            return f"Temporary breakpoint not installed. {result}"
        if current_use_pytest and "PDB post_mortem" in result:
            return f"Replay failed before test entry. Inspect the paused failure.\n{result}"
    response = send_to_pdb(f"tbreak {file_path}:{line_number}, {condition}")
    match = _BP_SET_RE.search(response)
    if not at_prompt or not match:
        return f"Did not continue. PDB response:\n{response}"
    run_until_bp = match[1]
    return send_pdb_command("c", timeout)


@_tool(_SESSION)
def set_breakpoint(file_path: str, line_number: int, condition: str = "") -> str:
    """Set a breakpoint at a line, optionally conditional. Tracked across restarts.

    Args:
        file_path: Path to the file (relative to the project root, or absolute).
        line_number: Line number for the breakpoint.
        condition: Optional Python expression; pdb stops only when it is true
                   (e.g. ``i == 99`` or ``user is None``).
    """
    if not pdb_running:
        return _no_pdb()
    if remote_mode:
        target = f"{file_path}:{line_number}"
    else:
        root = current_project_root or os.getcwd()
        abs_file_path = os.path.abspath(os.path.join(root, file_path))
        if not os.path.exists(abs_file_path):
            return f"Error: File not found at '{file_path}' (checked relative to {root} and as absolute)."
        target = f"{_relpath_for_pdb(abs_file_path)}:{line_number}"

    condition = condition.strip()
    response = send_to_pdb(f"b {target}" + (f", {condition}" if condition else ""))
    match = _BP_SET_RE.search(response)
    if not match:
        return f"Failed to set breakpoint. PDB response:\n{response}"
    return f"Breakpoint #{match.group(1)} set{' (if ' + condition + ')' if condition else ''}:\n{response}"


@_tool(_SESSION)
def clear_breakpoint(file_path: str, line_number: int) -> str:
    """Clear the breakpoint(s) at a specific line in a file.

    Args:
        file_path: Path to the file where the breakpoint exists.
        line_number: Line number of the breakpoint to clear.
    """
    if not pdb_running:
        return _no_pdb()
    abs_file_path = None
    if remote_mode:
        target = f"{file_path}:{line_number}"
    else:
        root = current_project_root or os.getcwd()
        abs_file_path = os.path.abspath(os.path.join(root, file_path))
        target = f"{_relpath_for_pdb(abs_file_path)}:{line_number}"

    response = send_to_pdb(f"cl {target}")
    if "Deleted breakpoint" in response:
        return f"Breakpoint cleared:\n{response}"
    if abs_file_path and "There is no breakpoint at" in response:
        # pdb has none there; drop any stale tracking so restarts agree.
        file_bps = breakpoints.get(abs_file_path, {})
        if file_bps.pop(line_number, None) is not None and not file_bps:
            breakpoints.pop(abs_file_path, None)
    return f"No breakpoint cleared. PDB response:\n{response}"


@_tool(_READ_ONLY)
def list_breakpoints() -> str:
    """List breakpoints known to PDB alongside those tracked for restarts."""
    if dap:
        return DAP_ACTIVE
    tracked = _format_tracked_breakpoints()
    tracked_text = "\n".join(tracked) if tracked else "None"
    if not pdb_running:
        return f"No active PDB session.\n\n--- Tracked Breakpoints ---\n{tracked_text}"
    pdb_response = send_to_pdb("b")
    return (
        f"--- PDB Breakpoints ---\n{pdb_response}\n\n"
        f"--- Tracked Breakpoints (restored on restart) ---\n{tracked_text}"
    )


@_tool(_ENDS_SESSION)
def restart_debug() -> str:
    """Restart the session with the same file/args/pytest flag (or reconnect remote).

    With pytest breakpoints, pause at test entry so they can fire before
    the failure. Send "c" to continue. Compact mode is preserved.
    """
    if dap:
        return DAP_ACTIVE
    keep_caveman = caveman_mode
    if remote_mode:
        host, port = remote_host, remote_port
        end_result = end_debug()
        reconnect = connect_remote_debug(host=host, port=port, caveman_mode=keep_caveman)
        return f"--- Remote Restart ---\nPrevious session: {end_result}\n\n{reconnect}"

    if not current_file:
        return "No debugging session was previously started to restart."
    file_to_debug, args_to_use, use_pytest = current_file, current_args, current_use_pytest
    end_result = end_debug() if pdb_running or _is_local_process_alive() else "Previous session had already ended."
    start_result = _start_debug(file_to_debug, use_pytest, args_to_use, keep_caveman, restarting=True)
    return f"--- Restart ---\nPrevious session: {end_result}\n\n{start_result}"


_EXAMINE_CODE = """\
import pprint
def _cut(s):
    return s if len(s) <= MAX else s[:MAX] + f'... [truncated; {len(s)} chars total]'
t = type(_v)
print('Type:', t.__qualname__ if t.__module__ == 'builtins' else t.__module__ + '.' + t.__qualname__)
try:
    print('Len:', len(_v))
except Exception:
    pass
try:
    r = repr(_v)
except Exception as e:
    r = None
    print('Value: <repr() failed: %r>' % (e,))
if r is not None:
    print('Value:', _cut(r))
    if PRETTY and len(r) <= MAX:
        p = pprint.pformat(_v, width=100)
        if p != r:
            print('Pretty:')
            print(_cut(p))
if ATTRS:
    names = dir(_v)
    public = [n for n in names if not n.startswith('__')]
    print('Attrs:', _cut(repr(public)), '(+%d dunder)' % (len(names) - len(public)))
"""


def _examine_command(expr: str, pretty: bool, attrs: bool, max_chars: int) -> str:
    """Build one pdb line that reports on ``expr`` without touching the frame.

    ``expr`` is evaluated once, in the current frame, and handed to helper
    code running in a throwaway namespace, so no names leak into the
    program being debugged.
    """
    code = (
        _EXAMINE_CODE.replace("MAX", str(max(int(max_chars), 100)))
        .replace("PRETTY", str(pretty))
        .replace("ATTRS", str(attrs))
    )
    return f"!__import__('builtins').exec({code!r}, {{'_v': ({expr})}})"


@_tool(_SESSION)
def examine_variable(variable_name: str, include_attrs: bool = False, max_chars: int = 4000) -> str:
    """Examine a variable or expression: type, length, value and (optionally) attributes.

    One round-trip; the expression is evaluated once in the current frame.

    Args:
        variable_name: Variable or expression (e.g. ``my_var``, ``self.data[0]``).
        include_attrs: Also list dir() attributes.  Always on when
                       caveman_mode is False.
        max_chars: Truncate the repr / pretty-print beyond this many characters.
    """
    if not pdb_running:
        return _no_pdb()
    expr = variable_name.strip()
    if not expr or "\n" in expr:
        return "Error: variable_name must be a single-line expression."
    response = send_to_pdb(
        _examine_command(
            expr, pretty=not caveman_mode, attrs=include_attrs or not caveman_mode, max_chars=max_chars
        )
    )
    if caveman_mode:
        return response
    return f"--- Variable Examination: {expr} ---\n{response}"


@_tool(_READ_ONLY)
def get_debug_status() -> str:
    """Get the current status of the debugging session and tracked state."""
    global pdb_running
    if dap:
        return dap_command("wait", timeout=0)
    if pdb_running and not _session_alive():
        pdb_running = False
        output = _format_output(_drain_queue())
        status = "Debugging session has ended " + (
            "(remote connection closed)." if remote_mode else "(process terminated)."
        )
        return f"{_truncate(output)}\n{status}" if output else status
    if not pdb_running:
        return "No active debugging session."

    tracked = _format_tracked_breakpoints() or "None"
    if remote_mode:
        lines = [
            "--- Debug Session Status ---",
            "Mode: remote",
            f"Remote host: {remote_host}:{remote_port}",
        ]
    else:
        assert pdb_process is not None
        lines = [
            "--- Debug Session Status ---",
            "Mode: local",
            f"PID: {pdb_process.pid}",
            f"Project Root: {current_project_root}",
            f"Debugging File: {current_file}",
            f"Using Pytest: {current_use_pytest}",
            f"Arguments: {current_args!r}",
        ]
    lines += [f"Caveman mode: {caveman_mode}", f"Tracked Breakpoints: {tracked}", ""]

    if not at_prompt:
        # Sending a command now would be read by the program, not pdb.
        lines.append("-- Program is running (not at a (Pdb) prompt). Use get_output or interrupt. --")
    elif caveman_mode:
        lines += ["-- Stack (w) --", send_to_pdb("w")]
    else:
        lines += ["-- Current location --", send_to_pdb("l .")]
    lines.append("--- End Status ---")
    return "\n".join(lines)


@_tool(_ENDS_SESSION)
def end_debug() -> str:
    """End local or remote PDB, or detach from debugpy and allow its worker to run."""
    global dap
    if dap:
        session, dap = dap, None
        try:
            session.disconnect()
        except ConnectionError:
            pass  # debugpy can send terminated before the disconnect response
        except (*_DAP_ERRORS, RequestError) as exc:
            return _truncate(f"DAP socket closed without confirmed detach: {exc}")
        return "Detached from debugpy."
    global pdb_process, pdb_running, output_thread, at_prompt, pending_breakpoint_command, startup_pending

    global run_until_bp
    run_until_bp = None
    if not pdb_running and pdb_process is None and remote_socket is None:
        return "No active debugging session to end."

    result_message = "Debugging session ended."
    if remote_mode or remote_socket is not None:
        if remote_socket is not None:
            with contextlib.suppress(OSError):
                remote_socket.sendall(b"q\n")  # politely ask pdb to quit
            _close_socket(remote_socket)
        _clear_remote_state()
    elif pdb_process is not None:
        proc = pdb_process
        if proc.poll() is None:
            # 1. Ask pdb to quit and close stdin (EOF also makes pdb exit).
            with contextlib.suppress(OSError, ValueError):
                if proc.stdin is not None:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                # 2. SIGTERM, then 3. SIGKILL the whole process group.
                _signal_group(proc, signal.SIGTERM)
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    _signal_group(proc, signal.SIGKILL)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        result_message = f"Warning: PDB process {proc.pid} did not exit after SIGKILL."
        # Reap any grandchildren left behind (e.g. python under `uv run`).
        if sys.platform != "win32":
            _signal_group(proc, signal.SIGKILL)

    pdb_process = None
    startup_pending = False
    pending_breakpoint_command = ""
    pdb_running = False
    at_prompt = False
    _set_caveman(False)  # don't leak into a later session started without it

    if output_thread is not None and output_thread.is_alive():
        output_thread.join(timeout=1.0)
        if output_thread.is_alive():
            log.warning("Output reader thread did not finish cleanly.")
    output_thread = None
    _drain_queue()
    return result_message


# --- Cleanup on exit --------------------------------------------------------


def cleanup() -> None:
    """Make sure the debuggee / socket does not outlive the server."""
    if dap or pdb_running or pdb_process is not None or remote_socket is not None:
        end_debug()


atexit.register(cleanup)


def main() -> None:
    """Run the MCP server over stdio."""
    # force=True: MCPServer() already called basicConfig at import time.
    logging.basicConfig(
        stream=sys.stderr,
        level=os.environ.get("MCP_PDB_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        force=True,
    )
    log.info("Starting mcp-pdb %s (python=%s, cwd=%s)", __version__, sys.executable, os.getcwd())
    mcp.run()


if __name__ == "__main__":
    main()
