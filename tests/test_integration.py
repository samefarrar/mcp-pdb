"""End-to-end tests that drive real pdb processes through the tool functions."""

import importlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

if TYPE_CHECKING:
    import mcp_pdb.main as m
else:  # mcp_pdb/__init__ re-exports main(), shadowing the submodule attribute
    m = importlib.import_module("mcp_pdb.main")

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


@pytest.fixture
def session():
    m.breakpoints.clear()
    yield m
    m.end_debug()
    m.breakpoints.clear()


@pytest.fixture
def project(tmp_path):
    """A non-uv project (requirements.txt marks the root) with two modules."""
    (tmp_path / "requirements.txt").touch()
    (tmp_path / "helper.py").write_text(
        textwrap.dedent(
            """\
            def double(v):
                out = v * 2
                return out
            """
        )
    )
    (tmp_path / "app.py").write_text(
        textwrap.dedent(
            """\
            import time
            from helper import double

            data = {"a": [1, 2, 3]}
            for i in range(5):
                y = double(i)
            time.sleep(2)
            print("slept")
            z = 1
            """
        )
    )
    return tmp_path


def _location(output: str) -> str:
    """'file.py(line)' of the last '> ...' location line in pdb output."""
    found = re.findall(r"^> .*?([^/\\]+\.py\(\d+\))", output, re.M)
    return found[-1] if found else ""


def test_commands_return_as_soon_as_prompt_appears(session, project):
    out = session.start_debug(str(project / "app.py"))
    assert "app.py(1)" in out
    start = time.monotonic()
    out = session.send_pdb_command("n")
    assert time.monotonic() - start < 1.0, "should not wait for a timeout"
    assert _location(out) == "app.py(2)"
    assert "-- Current location --" in out


def test_late_output_is_returned_not_dropped(session, project):
    session.start_debug(str(project / "app.py"))
    session.send_pdb_command("unt 7")
    out = session.send_pdb_command("n", timeout=0.3)  # time.sleep(2) is running
    assert "still running" in out
    out = session.get_output(timeout=10)
    assert "[At (Pdb) prompt]" in out
    out = session.send_pdb_command("n")
    assert "slept" in out


def test_breakpoints_in_other_files_survive_restart_with_condition(session, project):
    session.start_debug(str(project / "app.py"), caveman_mode=True)
    assert "Breakpoint #1" in session.set_breakpoint("helper.py", 2, condition="v == 3")
    session.send_pdb_command("b app.py:9")  # raw command is tracked too

    out = session.restart_debug()
    assert "helper.py:2: Breakpoint" in out
    assert "app.py:9: Breakpoint" in out
    assert session.caveman_mode is True, "restart must preserve caveman_mode"

    out = session.send_pdb_command("c")
    assert _location(out) == "helper.py(2)"
    assert session.send_pdb_command("p v").strip().endswith("3")


def test_clear_breakpoint_reports_truthfully(session, project):
    session.start_debug(str(project / "app.py"))
    assert "No breakpoint cleared" in session.clear_breakpoint("app.py", 9)
    session.set_breakpoint("app.py", 9)
    assert "Breakpoint cleared" in session.clear_breakpoint("app.py", 9)
    assert m.breakpoints == {}


def test_examine_variable_single_round_trip_and_no_pollution(session, project):
    session.start_debug(str(project / "app.py"))
    session.send_pdb_command("unt 5")
    out = session.examine_variable("data")
    assert "Type: dict" in out
    assert "Len: 1" in out
    assert "Attrs:" in out
    names = session.send_pdb_command("p sorted(k for k in dir() if not k.startswith('__'))")
    assert "'data'" in names
    assert "_v" not in names
    assert "inspect" not in names
    assert "NameError" in session.examine_variable("missing_name")


def test_status_does_not_send_commands_while_program_runs(session, project):
    session.start_debug(str(project / "app.py"))
    session.send_pdb_command("unt 7")
    session.send_pdb_command("n", timeout=0.2)
    assert "Program is running" in session.get_debug_status()


@posix_only
def test_interrupt_stops_in_user_code_even_with_breakpoints(session, project):
    session.start_debug(str(project / "app.py"))
    session.set_breakpoint("helper.py", 2, condition="v == 3")
    session.send_pdb_command("c")
    session.send_pdb_command("c", timeout=0.3)  # now inside time.sleep(2)
    out = session.interrupt()
    assert "Program interrupted" in out
    # Not bdb.py / pdb.py / linecache.py internals.  (With breakpoints active
    # pdb stops at the next user line event, i.e. once sleep() resumes.)
    assert _location(out).startswith("app.py("), out


def test_session_end_is_detected(session, project):
    session.start_debug(str(project / "app.py"))
    session.send_pdb_command("q")
    assert session.pdb_running is False
    assert "No active debugging session" in session.send_pdb_command("n")


def test_pytest_mode_stops_at_failure(session, tmp_path):
    (tmp_path / "requirements.txt").touch()
    (tmp_path / "test_x.py").write_text("def test_fail():\n    value = 41\n    assert value == 42\n")
    out = session.start_debug(str(tmp_path / "test_x.py"), use_pytest=True)
    assert "(Pdb)" in out
    assert session.send_pdb_command("p value").strip().splitlines()[1] == "41"


def test_pytest_mode_all_passing_explains(session, tmp_path):
    (tmp_path / "requirements.txt").touch()
    (tmp_path / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    out = session.start_debug(str(tmp_path / "test_ok.py"), use_pytest=True)
    assert out.startswith("pytest finished successfully")
    assert not session.pdb_running


@posix_only
@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not installed")
def test_uv_project_end_kills_whole_process_group(session, tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.10"\ndependencies = []\n'
    )
    (tmp_path / "app.py").write_text("import time\nwhile True:\n    time.sleep(0.1)\n")
    out = session.start_debug(str(tmp_path / "app.py"))
    assert "app.py(1)" in out, out
    pgid = session.pdb_process.pid
    session.send_pdb_command("c", timeout=0.3)
    out = session.interrupt()
    assert "Program interrupted" in out
    session.end_debug()
    with pytest.raises(ProcessLookupError):
        os.killpg(pgid, 0)


def test_remote_session_eof_is_detected(session, tmp_path):
    script = tmp_path / "remote.py"
    script.write_text(
        "from remote_pdb import RemotePdb\n"
        "x = 7\n"
        "RemotePdb('127.0.0.1', 0).set_trace()\n"
        "y = x + 1\n"
    )
    proc = subprocess.Popen(
        [sys.executable, str(script)], stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, text=True
    )
    try:
        assert proc.stderr is not None
        banner = proc.stderr.readline()
        port = int(re.search(r":(\d+)", banner).group(1))  # type: ignore[union-attr]
        out = session.connect_remote_debug("127.0.0.1", port, timeout=5)
        assert "Connected" in out
        session.get_output(timeout=5)
        assert session.send_pdb_command("p x").strip().splitlines()[1] == "7"
        out = session.send_pdb_command("c")
        assert "session has ended" in out
        assert session.pdb_running is False
    finally:
        proc.kill()
        proc.wait()


class _StdioClient:
    """Minimal raw JSON-RPC client for the server's stdio transport."""

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-c", "from mcp_pdb import main; main()"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.responses: dict[int, dict] = {}
        self.non_json: list[str] = []
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self.request(0, "initialize", protocolVersion="2025-06-18", capabilities={},
                     clientInfo={"name": "test", "version": "0"})  # fmt: skip
        self.wait(0)
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                self.non_json.append(line)
                continue
            if "id" in msg:
                self.responses[msg["id"]] = msg

    def send(self, msg):
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def request(self, id_, method, **params):
        self.send({"jsonrpc": "2.0", "id": id_, "method": method, "params": params})

    def call(self, id_, name, **arguments):
        self.request(id_, "tools/call", name=name, arguments=arguments)

    def wait(self, *ids, timeout=30.0):
        deadline = time.monotonic() + timeout
        while not all(i in self.responses for i in ids):
            assert time.monotonic() < deadline, f"no response for {ids}"
            time.sleep(0.01)
        return [self.responses[i] for i in ids]

    def text(self, id_):
        return self.wait(id_)[0]["result"]["content"][0]["text"]

    def close(self):
        self.proc.kill()
        self.proc.wait()


@pytest.fixture
def stdio_client():
    client = _StdioClient()
    yield client
    client.close()


def test_mcp_stdio_stream_is_pure_json_and_calls_are_serialised(stdio_client, project):
    """Pipelined calls (mcp>=2 runs sync tools in threads) must not interleave."""
    c = stdio_client
    c.call(1, "start_debug", file_path=str(project / "app.py"), caveman_mode=True)
    c.call(2, "send_pdb_command", command="p 'first'")
    c.call(3, "send_pdb_command", command="n")
    c.call(4, "end_debug")
    c.wait(1, 2, 3, 4)
    assert c.text(2).splitlines()[-1] == "'first'"
    assert "app.py(2)" in c.text(3)
    assert c.non_json == []


def test_mcp_tool_listing_and_plain_text_results(stdio_client):
    c = stdio_client
    init = c.wait(0)[0]["result"]
    assert init["serverInfo"]["name"] == "mcp-pdb"
    assert "start_debug" in init["instructions"]

    c.request(1, "tools/list")
    tools = {t["name"]: t for t in c.wait(1)[0]["result"]["tools"]}
    assert {"start_debug", "get_output", "interrupt", "end_debug"} <= set(tools)
    assert "connect_dap" in tools
    assert "evaluate" in tools["dap_command"]["inputSchema"]["properties"]["action"]["enum"]
    assert all("outputSchema" not in t for t in tools.values())
    assert tools["list_breakpoints"]["annotations"]["readOnlyHint"] is True
    assert tools["end_debug"]["annotations"]["destructiveHint"] is True

    c.call(2, "get_debug_status")
    result = c.wait(2)[0]["result"]
    assert "structuredContent" not in result, "text must not be sent twice"


@posix_only
def test_mcp_interrupt_reaches_an_in_flight_continue(stdio_client, tmp_path):
    """interrupt skips the session lock, so it works while `c` is blocking."""
    (tmp_path / "requirements.txt").touch()
    (tmp_path / "spin.py").write_text("import time\nwhile True:\n    time.sleep(0.05)\n")
    c = stdio_client
    c.call(1, "start_debug", file_path=str(tmp_path / "spin.py"), caveman_mode=True)
    c.wait(1)
    c.call(2, "send_pdb_command", command="c", timeout=20)
    time.sleep(0.5)
    started = time.monotonic()
    c.call(3, "interrupt")
    assert "in-flight command" in c.text(3)
    assert "Program interrupted" in c.text(2)
    assert time.monotonic() - started < 5, "continue should end at the interrupt, not its timeout"
    c.call(4, "end_debug")
    c.wait(4)


def test_raw_breakpoint_conditions_survive_restart(session, project):
    session.start_debug(str(project / "app.py"), caveman_mode=True)
    session.send_pdb_command("b helper.py:2, v in (3, 4)", timeout=0)
    assert "Breakpoint 1" in session.get_output()
    session.send_pdb_command("break app.py:6, i == 0")
    session.send_pdb_command("condition 2 i == 4")
    session.restart_debug()
    assert _location(session.send_pdb_command("c")) == "helper.py(2)"
    assert session.send_pdb_command("p v").strip().endswith("3")


def test_wait_when_already_at_prompt_returns_immediately(session, project):
    session.start_debug(str(project / "app.py"))
    start = time.monotonic()
    assert "[At (Pdb) prompt]" in session.get_output(timeout=2)
    assert time.monotonic() - start < 1


def test_status_returns_final_output_after_timeout(session, project):
    session.start_debug(str(project / "app.py"))
    session.send_pdb_command("!print('last message'); __import__('os')._exit(0)", timeout=0)
    assert session.stream_eof.wait(3)
    session.pdb_process.wait(timeout=3)
    assert "last message" in session.get_debug_status()
    assert not session.pdb_running


@pytest.mark.parametrize(
    ("response", "expected"),
    [(b"(Pdb) \r\n42\n(Pdb) ", "42"), (b"(Pdb) 42\n(Pdb) ", "42"), (b"(Pdb) (Pdb) ", "")],
)
def test_remote_queued_command_and_disconnect(session, monkeypatch, response, expected):
    peer, client = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: client)
    with peer:
        peer.settimeout(3)
        assert "No prompt yet" in session.connect_remote_debug(timeout=0, caveman_mode=True)

        def respond():
            with peer.makefile("rb") as commands:
                if commands.readline() == b"p x\n":
                    peer.sendall(response)

        responder = threading.Thread(target=respond, daemon=True)
        responder.start()
        assert session.send_pdb_command("p x", timeout=2).strip() == f"Command output:\n{expected}".strip()
        responder.join(timeout=3)
        assert session.end_debug() == "Debugging session ended."
        assert peer.recv(16) == b"q\n"
        assert peer.recv(16) == b""
        assert not session.remote_mode
        assert session.remote_socket is None


def test_remote_closed_during_connect(session, monkeypatch):
    peer, client = socket.socketpair()
    peer.sendall(b"server stopped\n")
    peer.close()
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: client)
    result = session.connect_remote_debug(timeout=0)
    assert "closed" in result
    assert "server stopped" in result
    assert not session.pdb_running
    assert client.fileno() == -1


def test_pytest_exact_case_and_replay_through_mcp(stdio_client, tmp_path):
    (tmp_path / "requirements.txt").touch()
    path = tmp_path / "test_cart.py"
    path.write_text(
        "import pytest\n"
        "def price(qty):\n"
        "    return 19 * qty\n"
        "class TestCart:\n"
        "    @pytest.mark.parametrize('qty', [1, 2], ids=['first', 'two / large'])\n"
        "    def test_price(self, qty):\n"
        "        total = price(qty)\n"
        "        assert total == 42\n"
    )
    node = f"{path}::TestCart::test_price[two / large]"
    c = stdio_client
    c.call(1, "start_debug", file_path=node, caveman_mode=True)
    assert "assert 38 == 42" in c.text(1), c.text(1)
    assert "test session starts" not in c.text(1)
    c.call(2, "send_pdb_command", command="p total")
    assert c.text(2).strip().endswith("38")
    c.call(3, "set_breakpoint", file_path=path.name, line_number=3, condition="qty == 2")
    assert "Breakpoint #1" in c.text(3)
    c.call(4, "restart_debug")
    assert "test_cart.py::TestCart::test_price[two / large]" in c.text(4)
    assert _location(c.text(4)) == "test_cart.py(7)", c.text(4)
    c.call(5, "send_pdb_command", command="c")
    assert _location(c.text(5)) == "test_cart.py(3)", c.text(5)
    c.call(6, "send_pdb_command", command="p qty")
    assert c.text(6).strip().endswith("2")
    c.call(7, "end_debug")
    c.wait(7)


def test_pytest_missing_case_never_runs_the_file(session, tmp_path):
    path = tmp_path / "test_x.py"
    path.write_text("def test_other():\n    assert False\n")
    out = session.start_debug(f"{path}::test_missing", use_pytest=True)
    assert "ERROR: not found" in out, out
    assert "nothing to debug" not in out
    assert not session.pdb_running


def test_delayed_pytest_replay_restores_breakpoints_once(session, tmp_path, monkeypatch):
    path = tmp_path / "test_x.py"
    path.write_text("def test_x():\n    value = 41\n    value += 1\n    assert value == 0\n")
    session.start_debug(f"{path}::test_x")
    assert "Breakpoint #1" in session.set_breakpoint(path.name, 3)
    monkeypatch.setattr(session, "STARTUP_TIMEOUT", 0)
    assert "Use get_output" in session.restart_debug()
    assert _location(session.get_output()) == "test_x.py(2)"
    assert _location(session.send_pdb_command("c")) == "test_x.py(3)"
    assert "cleared" in session.clear_breakpoint(path.name, 3)
    assert not session.breakpoints
    assert "Use get_output" in session.restart_debug()
    assert _location(session.get_output()) == "test_x.py(4)"


def _dap_packet(**message):
    body = json.dumps(message, ensure_ascii=False).encode()
    return f"Content-Length: {len(body)}\r\n\r\n".encode() + body


def test_dap_debugpy_session(session, monkeypatch):
    monkeypatch.setattr(session, "current_file", "previous.py")
    client, peer = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: client)

    def reply(seq, **body):
        return _dap_packet(type="response", request_seq=seq, success=True, body=body)

    frame = {"name": "square", "line": 8, "id": 42, "source": {"path": "job.py"}}
    stop = _dap_packet(type="event", event="stopped", body={"threadId": 9, "reason": "exception"})
    with peer:
        # debugpy can stop before it acknowledges attach.
        peer.sendall(
            reply(1)
            + _dap_packet(type="event", event="initialized")
            + reply(3)
            + reply(4)
            + stop
            + reply(2)
            + reply(5, stackFrames=[frame])
        )
        assert "[42] square at job.py:8" in session.connect_dap(5678)
        assert "DAP session active" in session.start_debug("job.py")
        assert "DAP session active" in session.restart_debug()
        assert "already active" in session.connect_dap(5679)
        assert "DAP session active" in session.connect_remote_debug()
        peer.sendall(
            _dap_packet(type="response", request_seq=6, success=False, message="no such name")
            + reply(7, scopes=[{"name": "Locals", "variablesReference": 12}])
            + reply(8, variables=[{"name": "x", "value": "-4"}])
        )
        assert "no such name" in session.dap_command("evaluate", expression="y", frame_id=42)
        assert "x = -4" in session.dap_command("locals", frame_id=42)
        peer.sendall(reply(9) + stop[:12])
        assert "Running" in session.dap_command("continue", timeout=0.01)
        peer.sendall(stop[12:] + reply(10, stackFrames=[frame]) + reply(11, result="16"))
        assert "Stopped (exception)" in session.dap_command("wait", timeout=0)
        assert session.dap_command("evaluate", expression="x*x", frame_id=42) == "16"
        with patch.object(session.dap, "_read", side_effect=TimeoutError):
            assert "Still attached" in session.dap_command(
                "evaluate", expression="slow()", frame_id=42
            )
        peer.sendall(reply(12, result="late") + reply(13, result="-4") + reply(14))
        assert session.dap_command("evaluate", expression="x", frame_id=42) == "-4"
        assert "Detached" in session.end_debug()
        assert "No debugging session" in session.restart_debug()
        assert session.dap is None
        with peer.makefile("rb") as stream:
            requests = []
            while header := stream.readline():
                size = int(header.split(b":")[1])
                assert stream.readline() == b"\r\n"
                requests.append(json.loads(stream.read(size)))
        assert [r["command"] for r in requests] == [
            "initialize",
            "attach",
            "setExceptionBreakpoints",
            "configurationDone",
            "stackTrace",
            "evaluate",
            "scopes",
            "variables",
            "continue",
            "stackTrace",
            "evaluate",
            "evaluate",
            "evaluate",
            "disconnect",
        ]
        assert requests[2]["arguments"]["filters"] == ["uncaught"]
        assert requests[7]["arguments"]["variablesReference"] == 12
        assert requests[8]["arguments"]["threadId"] == 9
        assert requests[10]["arguments"]["frameId"] == 42
        assert requests[-1]["arguments"]["terminateDebuggee"] is False


@pytest.mark.parametrize(
    "data", [b"", b"Content-Length: 999999999\r\n\r\n", b"Content-Length: 1\r\n\r\n{"]
)
def test_bad_dap_attach_releases_session(session, monkeypatch, data):
    client, peer = socket.socketpair()
    monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: client)
    with peer:
        peer.sendall(data)
        peer.shutdown(socket.SHUT_WR)
        assert "Could not attach" in session.connect_dap(5678)
        assert session.dap is None
        assert client.fileno() == -1


def test_failure_summary_and_conditional_replay(stdio_client, tmp_path):
    (tmp_path / "requirements.txt").touch()
    path = tmp_path / "test_values.py"
    path.write_text(
        "def calculate():\n"
        "    api_token = 'hide' + str(123)\n"
        "    rows = list(range(1000))\n"
        "    for i in rows:\n"
        "        value = i + 1\n"
        "    raise ValueError('bad total')\n"
        "def test_x():\n"
        "    calculate()\n"
    )
    c = stdio_client
    c.call(1, "debug_failure", file_path=f"{path}::test_x")
    out = c.text(1)
    assert "ValueError" in out
    assert "bad total" in out
    assert "in test_x" in out
    assert "in calculate" in out
    assert "->" in out
    assert "value = 1000" in out
    assert "rows = <list len=1000>" in out
    assert "hide123" not in out
    assert "api_token = <redacted>" in out
    c.call(2, "run_until", file_path=path.name, line_number=5, condition="i == 873", replay=True)
    assert "test_values.py(5)" in c.text(2)
    c.call(3, "send_pdb_command", command="p (i, value)")
    assert "(873, 873)" in c.text(3)
    c.call(4, "list_breakpoints")
    assert "test_values.py:5" not in c.text(4)
    c.call(5, "end_debug")
    c.wait(5)


def test_failure_summary_does_not_inspect_unrelated_session(session, project):
    test = project / "test_good.py"
    test.write_text("def test_good():\n    assert True\n")
    assert "No failure" in session.debug_failure(str(test))
    session.start_debug(str(project / "app.py"))
    assert "already active" in session.debug_failure(str(test))
    assert "Invalid condition" in session.run_until("app.py", 7, "bad +", replay=True)
    assert "single line" in session.run_until("app.py", 7, "True;;continue")
    assert "app.py(1)" in session.send_pdb_command("w")


def test_conditional_stop_does_not_replace_saved_breakpoint(session, project):
    session.start_debug(str(project / "app.py"))
    session.set_breakpoint("app.py", 6, "i == 4")
    out = session.run_until("app.py", 6, "i == 2")
    assert "app.py(6)" in out
    assert "i == 4" in session.list_breakpoints()
    assert "i == 2" not in session.list_breakpoints()
    assert "app.py(6)" in session.send_pdb_command("c")
    assert "4" in session.send_pdb_command("p i")


def test_dap_temporary_breakpoint_cleared_after_wait(session, monkeypatch):
    client, peer = socket.socketpair()
    with client, peer:
        debugger = session.DapSession(client)
        monkeypatch.setattr(session, "dap", debugger)
        debugger.stop = {"threadId": 1, "reason": "breakpoint"}
        with patch.object(debugger, "_request") as request:
            request.side_effect = [
                {"breakpoints": [{"verified": False}]},
                {},
                {"breakpoints": [{"verified": True, "line": 7}]},
                {},
                {},
                {"stackFrames": [{"id": 2, "name": "loop", "line": 7}]},
            ]
            assert "not verified" in session.run_until("/job.py", 7, "i > 3")
            assert request.call_args.kwargs["breakpoints"] == []
            assert "Running" in session.run_until("/job.py", 7, "i > 3", timeout=0)
            assert request.call_args_list[2].kwargs["breakpoints"] == [
                {"condition": "i > 3", "line": 7}
            ]
            peer.sendall(
                _dap_packet(
                    type="event", event="stopped", body={"threadId": 1, "reason": "breakpoint"}
                )
            )
            assert "loop" in session.dap_command("wait")
            assert request.call_args_list[4].kwargs["breakpoints"] == []
            assert debugger.temporary_source is None


@pytest.mark.parametrize("timeout", [0, 5])
def test_earlier_breakpoint_cancels_run_until(session, project, timeout):
    session.start_debug(str(project / "app.py"), caveman_mode=True)
    session.set_breakpoint("app.py", 6, "i == 1")
    session.run_until("app.py", 6, "i == 2", timeout=timeout)
    if timeout == 0:
        session.get_output()
    assert session.send_pdb_command("p i").strip().endswith("1")
    session.run_until("app.py", 6, "i == 4")
    assert session.send_pdb_command("p i").strip().endswith("4")


def test_fixture_failure_stays_paused_on_replay(session, project):
    test = project / "test_fixture.py"
    test.write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def data():\n"
        "    locals = 42\n"
        "    raise ValueError('fixture setup')\n"
        "def test_x(data):\n"
        "    pass\n"
    )
    summary = session.debug_failure(str(test))
    assert "Locals:\nlocals = 42" in summary
    assert "before test entry" in session.run_until(test.name, 5, "True", replay=True)
    assert session.send_pdb_command("p locals").strip().endswith("42")


@pytest.mark.parametrize(
    ("job", "question", "answer"),
    [
        ("ledger", "sorted(set(k[0] for k in stock))", "['east']"),
        ("correlate", "next(b - a for a, b in zip(actual, expected) if a != b)", "3"),
        ("reading", "next(i for i, (n, _) in enumerate(output) if i != n)", "2048"),
    ],
)
def test_pipeline_examples_keep_failed_batch(session, project, job, question, answer):
    for path in (Path(__file__).parents[1] / "examples").glob("*.py"):
        shutil.copy(path, project)
    (project / "conftest.py").write_text("import batch\nbatch.RECORDS = 50000\n")
    summary = session.debug_failure(f"{project / 'pipelines.py'}::test_{job}")
    assert "totals = <list len=4096>" in summary
    assert "ValueError" in summary
    identity = session.send_pdb_command("p id(totals)")
    assert identity.splitlines()[-1].isdigit()
    assert session.send_pdb_command(f"p {question}").strip().endswith(answer)
    assert session.send_pdb_command("p id(totals)") == identity
