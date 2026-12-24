"""Synchronous Debug Adapter Protocol client for one attached debugpy worker."""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    import socket

Action = Literal["stack", "locals", "evaluate", "next", "stepIn", "stepOut", "continue", "wait"]


class RequestError(Exception):
    """A rejected command leaves the session usable."""


class ResponseTimeout(TimeoutError):
    """The complete request was sent and a late reply can be skipped by sequence ID."""


class DapSession:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buffer = bytearray()
        self.seq = 0
        self.temporary_source: str | None = None
        self.stop: dict[str, Any] | None = None

    def _send(self, command: str, **arguments: Any) -> int:
        self.seq += 1
        data = json.dumps(
            {
                "seq": self.seq,
                "type": "request",
                "command": command,
                "arguments": arguments,
            }
        ).encode()
        self.sock.settimeout(10)
        self.sock.sendall(f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
        return self.seq

    def _fill(self, deadline: float | None) -> None:
        if deadline is None:
            self.sock.setblocking(False)
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("DAP response timed out")
            self.sock.settimeout(remaining)
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("Debugger disconnected")
        self.buffer.extend(chunk)

    def _read(self, deadline: float | None) -> dict[str, Any]:
        # Consume only complete frames, so a timed-out wait can resume mid-message.
        while (pos := self.buffer.find(b"\r\n\r\n")) < 0:
            if len(self.buffer) > 8192:
                raise ValueError("Oversized DAP header")
            self._fill(deadline)
        header = self.buffer[:pos].decode("ascii")
        lengths = re.findall(r"^Content-Length:[ \t]*([0-9]+)\r?$", header, re.I | re.M)
        if pos > 8192 or len(lengths) != 1 or not 0 < int(lengths[0]) <= 16 * 1024 * 1024:
            raise ValueError("Invalid DAP Content-Length")
        start = pos + 4
        end = start + int(lengths[0])
        while len(self.buffer) < end:
            self._fill(deadline)
        message = json.loads(self.buffer[start:end])
        del self.buffer[:end]
        if not isinstance(message, dict):
            raise ValueError("Invalid DAP message")
        event = message.get("event")
        if event in ("terminated", "exited"):
            raise ConnectionError("Debug session ended")
        if event == "stopped":
            self.stop = message["body"]
        elif event == "continued":
            self.stop = None
        return message

    def _request(self, command: str, timeout: float = 10, **arguments: Any) -> dict[str, Any]:
        seq = self._send(command, **arguments)
        deadline = time.monotonic() + timeout
        while True:
            try:
                message = self._read(deadline)
            except TimeoutError as exc:
                raise ResponseTimeout(f"No {command} reply after {timeout:g}s") from exc
            if message.get("request_seq") == seq:
                if not message.get("success"):
                    raise RequestError(message.get("message") or f"{command} failed")
                return message.get("body", {})

    def attach(self) -> None:
        self._request(
            "initialize",
            adapterID="python",
            clientID="mcp-pdb",
            pathFormat="path",
            linesStartAt1=True,
            columnsStartAt1=True,
        )
        # debugpy defers the attach response until configurationDone.
        attach = self._send("attach", justMyCode=False, subProcess=False)
        deadline = time.monotonic() + 10
        exceptions = None
        attached = configured = False
        config = None
        while not (attached and configured):
            message = self._read(deadline)
            if message.get("event") == "initialized" and exceptions is None:
                exceptions = self._send("setExceptionBreakpoints", filters=["uncaught"])
            elif message.get("type") == "response":
                if not message["success"]:
                    raise RequestError(message.get("message") or "Attach failed")
                if message["request_seq"] == attach:
                    attached = True
                elif message["request_seq"] == exceptions:
                    config = self._send("configurationDone")
                elif message["request_seq"] == config:
                    configured = True

    def disconnect(self) -> None:
        try:
            self._request("disconnect", terminateDebuggee=False)
        finally:
            self.sock.close()

    def _clear_temporary(self) -> None:
        if self.temporary_source:
            self._request("setBreakpoints", source={"path": self.temporary_source}, breakpoints=[])
            self.temporary_source = None

    def run_until(self, path: str, line: int, condition: str, timeout: float) -> str:
        if not self.stop:
            return 'Use dap_command("wait") until the worker stops.'
        self._clear_temporary()
        self.temporary_source = path
        try:
            reply = self._request(
                "setBreakpoints",
                source={"path": path},
                breakpoints=[{"line": line, "condition": condition}],
            )
            points = reply["breakpoints"]
            if not points or not points[0]["verified"] or points[0].get("line", line) != line:
                return "Breakpoint not verified at that line. Check the worker path and line."
            return self.command("continue", timeout=timeout)
        finally:
            if self.stop:
                self._clear_temporary()

    def command(
        self, action: Action, expression: str = "", frame_id: int | None = None, timeout: float = 5
    ) -> str:
        if action == "wait":
            deadline = time.monotonic() + timeout if timeout else None
            while not self.stop:
                try:
                    self._read(deadline)
                except (TimeoutError, BlockingIOError):
                    return (
                        'Running. Use dap_command("wait") for the next stop or end_debug to detach.'
                    )
            self._clear_temporary()
            action = "stack"
        if not self.stop:
            return 'No stop yet. Use dap_command("wait").'
        thread = self.stop["threadId"]
        if action in ("next", "stepIn", "stepOut", "continue"):
            previous = self.stop
            self.stop = None
            try:
                self._request(action, threadId=thread)
            except RequestError:
                self.stop = previous
                raise
            return self.command("wait", timeout=timeout)

        if action == "stack" or frame_id is None:
            frames = self._request("stackTrace", threadId=thread)["stackFrames"]
            if not frames:
                return "No stack frames available."
            if action == "stack":
                reason = self.stop["reason"]
                detail = self.stop.get("text") or self.stop.get("description") or ""
                lines = [f"Stopped ({reason}) {detail}".rstrip()]
                if detail == "exception: type unknown":
                    lines.append(
                        "For Ray post-mortem, start workers with PYDEVD_USE_SYS_MONITORING=NO."
                    )
                for frame in frames:
                    source = frame.get("source") or {}
                    path = source.get("path") or source.get("name", "?")
                    lines.append(f"[{frame['id']}] {frame['name']} at {path}:{frame['line']}")
                return "\n".join(lines)
            frame_id = frames[0]["id"]
        if action == "evaluate":
            if not expression.strip():
                return "Provide an expression to evaluate."
            return self._request(
                "evaluate",
                frameId=frame_id,
                expression=expression,
                context="watch",
                timeout=max(timeout, 10),
            )["result"]
        scopes = self._request("scopes", frameId=frame_id)["scopes"]
        for scope in scopes:
            if scope.get("presentationHint") == "locals" or scope["name"] == "Locals":
                variables = self._request(
                    "variables", variablesReference=scope["variablesReference"]
                )
                return (
                    "\n".join(f"{v['name']} = {v['value']}" for v in variables["variables"])
                    or "No locals."
                )
        return "No locals scope available."
