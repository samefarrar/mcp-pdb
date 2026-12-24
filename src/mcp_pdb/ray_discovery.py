"""Find debugpy listeners through Ray's dashboard State API without importing Ray."""

import json
import os
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

DEFAULT_ADDRESS = "http://127.0.0.1:8265"


@dataclass(frozen=True)
class PausedWorker:
    worker_id: str
    host: str
    port: int
    task_names: tuple[str, ...]


def _local_token() -> str:
    token = os.getenv("RAY_AUTH_TOKEN", "").strip()
    if not token:
        path = Path(os.getenv("RAY_AUTH_TOKEN_PATH") or Path.home() / ".ray" / "auth_token")
        try:
            with path.open() as token_file:
                token = next((line.strip() for line in token_file if line.strip()), "")
        except (OSError, UnicodeError) as exc:
            raise ValueError(
                "Could not read the Ray dashboard token. Check RAY_AUTH_TOKEN_PATH."
            ) from exc
    if not token or not token.isascii() or not token.isprintable():
        raise ValueError("Invalid Ray dashboard token.")
    return token


def _fetch(address: str, path: str) -> dict[str, Any]:
    url = urlsplit(address)
    host = url.hostname
    if url.scheme not in ("http", "https") or not host or url.query or url.fragment or url.username:
        raise ValueError("Use an HTTP or HTTPS Ray dashboard URL.")
    if host == "localhost":
        host = "127.0.0.1"
    # Direct HTTP avoids forwarding credentials through proxies or redirects.
    connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
    headers = {}
    while True:
        with closing(connection(host, url.port or connection.default_port, timeout=5)) as conn:
            conn.request("GET", url.path.rstrip("/") + path, headers=headers)
            with conn.getresponse() as response:
                if (
                    response.status == 401
                    and not headers
                    and host in ("127.0.0.1", "::1")
                    and os.getenv("RAY_AUTH_MODE") != "disabled"
                ):
                    headers = {"Authorization": f"Bearer {_local_token()}"}
                    continue
                if response.status in (401, 403):
                    raise ValueError(
                        "Ray dashboard authentication failed. Check the local Ray token or use connect_dap."
                    )
                if response.status != 200:
                    raise ValueError(f"Ray dashboard returned HTTP {response.status}.")
                return json.loads(response.read(16 * 1024 * 1024))


def _state(
    address: str, resource: str, key: str, predicate: str, value: str
) -> list[dict[str, Any]]:
    query = urlencode(
        {
            "detail": resource == "workers",
            "limit": 10000,
            "timeout": 5,
            "filter_keys": key,
            "filter_predicates": predicate,
            "filter_values": value,
        }
    )
    try:
        payload = _fetch(address, f"/api/v0/{resource}?{query}")
    except (OSError, HTTPException, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read Ray {resource}. Check the dashboard URL. {exc}") from exc

    try:
        if payload["result"] is not True:
            raise ValueError(f"Ray {resource} query failed: {payload['msg']}")
        data = payload["data"]["result"]
        rows = data["result"]
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise TypeError
        # A missing worker or task could make a duplicate name look unique.
        if (
            data.get("partial_failure_warning")
            or data.get("warnings")
            or data["num_filtered"] > len(rows)
            # Worker totals include workers excluded by the paused-threads filter.
            or (resource == "tasks" and data["total"] > data["num_after_truncation"])
        ):
            raise ValueError(f"Ray returned incomplete {resource} data. Use connect_dap instead.")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"Invalid Ray dashboard {resource} response.") from exc
    return rows


def paused_workers(address: str = DEFAULT_ADDRESS) -> list[PausedWorker]:
    """List live workers waiting for debugpy, including those without task metadata."""
    workers = []
    for row in _state(address, "workers", "num_paused_threads", "!=", "0"):
        if row.get("is_alive") is not True or row.get("worker_type") != "WORKER":
            continue
        # The debugger port stays open after the last paused thread resumes.
        paused = row.get("num_paused_threads")
        if type(paused) is not int or paused <= 0:
            continue
        worker_id, host, port = row.get("worker_id"), row.get("ip"), row.get("debugger_port")
        if not (
            isinstance(worker_id, str)
            and worker_id
            and isinstance(host, str)
            and type(port) is int
            and 1 <= port <= 65535
        ):
            raise ValueError("Invalid Ray worker ID or debugger endpoint.")
        workers.append((worker_id, str(ip_address(host)), port))

    if not workers:
        return []

    names: dict[str, set[str]] = defaultdict(set)
    try:
        tasks = _state(address, "tasks", "state", "=", "RUNNING")
    except ValueError:
        tasks = []  # Incomplete names are ambiguous, but full worker IDs still work.
    for task in tasks:
        worker_id, name = task.get("worker_id"), task.get("name")
        if (
            task.get("state") == "RUNNING"
            and isinstance(worker_id, str)
            and isinstance(name, str)
            and name
        ):
            names[worker_id].add(name)
    return [
        PausedWorker(worker_id, host, port, tuple(sorted(names[worker_id])))
        for worker_id, host, port in workers
    ]


def resolve_worker(workers: list[PausedWorker], target: str) -> PausedWorker:
    """Resolve one exact task name or full worker ID, never an arbitrary first match."""
    matches = [w for w in workers if target == w.worker_id]
    if not matches:
        matches = [w for w in workers if target in w.task_names]
    if not matches:
        raise ValueError(
            f"No paused Ray worker matches {target!r}. Check the task name or worker ID."
        )
    if len(matches) > 1:
        ids = ", ".join(w.worker_id for w in matches)
        raise ValueError(f"Multiple paused Ray workers match {target!r}. Use a worker ID: {ids}")
    return matches[0]
