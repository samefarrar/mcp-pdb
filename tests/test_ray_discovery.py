"""Ray dashboard discovery and exact worker selection."""

import json
from contextlib import nullcontext
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest

from mcp_pdb.ray_discovery import PausedWorker, paused_workers, resolve_worker

WORKER = {
    "worker_id": "abc",
    "ip": "10.0.0.1",
    "debugger_port": 5678,
    "worker_type": "WORKER",
    "is_alive": True,
    "num_paused_threads": 1,
}


def reply(body=b"", status=200):
    return nullcontext(Mock(status=status, read=Mock(return_value=body)))


@pytest.fixture
def conn():
    with patch("mcp_pdb.ray_discovery.HTTPConnection") as connection:
        yield connection.return_value


def response(*rows, **overrides):
    data = {
        "result": rows,
        "num_filtered": len(rows),
        "total": len(rows),
        "num_after_truncation": len(rows),
        **overrides,
    }
    return reply(json.dumps({"result": True, "data": {"result": data}}).encode())


def test_discovery_joins_running_tasks_to_paused_workers(conn):
    workers = response(
        WORKER,
        WORKER | {"worker_id": "def", "debugger_port": 5679},
        WORKER | {"is_alive": False},
        WORKER | {"num_paused_threads": 0},
        WORKER | {"worker_type": "DRIVER"},
        total=20,
    )
    tasks = response(
        {"worker_id": "abc", "name": "square", "state": "RUNNING"},
        {"worker_id": "abc", "name": "Actor.run", "state": "RUNNING"},
        {"worker_id": "abc", "name": "old", "state": "FINISHED"},
        {"worker_id": "ghi", "name": "square", "state": "RUNNING"},
    )
    conn.getresponse.side_effect = [workers, tasks]
    found = paused_workers("http://head/ray/")
    assert found == [
        PausedWorker("abc", "10.0.0.1", 5678, ("Actor.run", "square")),
        PausedWorker("def", "10.0.0.1", 5679, ()),
    ]
    assert resolve_worker(found, "square") == found[0]
    assert resolve_worker(found, "def") == found[1]
    worker_url, task_url = [urlsplit(call.args[1]) for call in conn.request.call_args_list]
    assert worker_url.path == "/ray/api/v0/workers"
    assert parse_qs(worker_url.query)["detail"] == ["True"]
    assert parse_qs(worker_url.query)["filter_keys"] == ["num_paused_threads"]
    assert task_url.path == "/ray/api/v0/tasks"
    assert parse_qs(task_url.query)["filter_values"] == ["RUNNING"]


def test_empty_cluster_skips_tasks(conn):
    conn.getresponse.return_value = response()
    assert paused_workers() == []
    conn.request.assert_called_once()


def test_requires_unambiguous_exact_match():
    found = [
        PausedWorker("abc", "10.0.0.1", 5678, ("square",)),
        PausedWorker("def", "10.0.0.1", 5679, ("square",)),
    ]
    with pytest.raises(ValueError, match=r"Multiple.*abc, def"):
        resolve_worker(found, "square")
    for target in ("ab", "squ", "Square", ""):
        with pytest.raises(ValueError, match="No paused"):
            resolve_worker(found, target)


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (reply(b"<html>"), "Could not read Ray"),
        (reply(b'{"result":false,"msg":"GCS unavailable"}'), "GCS unavailable"),
        (reply(b'{"result":true}'), "Invalid Ray dashboard"),
        (response(WORKER, num_filtered=2), "incomplete"),
        (response(WORKER | {"debugger_port": 65536}), "endpoint"),
    ],
)
def test_dashboard_failure(conn, reply, message):
    conn.getresponse.return_value = reply
    with pytest.raises(ValueError, match=message):
        paused_workers()


def test_rejects_non_http_url():
    with pytest.raises(ValueError, match="HTTP"):
        paused_workers("file:///etc")


@pytest.mark.parametrize("source", ["env", "file", "default"])
def test_challenged_local_dashboard_uses_ray_token(conn, monkeypatch, tmp_path, source):
    monkeypatch.delenv("RAY_AUTH_MODE", raising=False)
    monkeypatch.delenv("RAY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("RAY_AUTH_TOKEN_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ray").mkdir()
    (tmp_path / ".ray" / "auth_token").write_text("default\n")
    if source != "default":
        token_file = tmp_path / "custom"
        token_file.write_text("\nfile\n")
        monkeypatch.setenv("RAY_AUTH_TOKEN_PATH", str(token_file))
    if source == "env":
        monkeypatch.setenv("RAY_AUTH_TOKEN", "env")
    conn.getresponse.side_effect = [reply(status=401), response()]
    assert paused_workers() == []
    first, second = conn.request.call_args_list
    assert first.kwargs["headers"] == {}
    assert second.kwargs["headers"] == {"Authorization": f"Bearer {source}"}


@pytest.mark.parametrize(("address", "status"), [("http://head", 401), ("http://127.0.0.1", 302)])
def test_no_token_forwarding(conn, monkeypatch, address, status):
    monkeypatch.setenv("RAY_AUTH_TOKEN", "secret")
    conn.getresponse.return_value = reply(status=status)
    with pytest.raises(ValueError, match="Ray dashboard"):
        paused_workers(address)
    conn.request.assert_called_once()
    assert conn.request.call_args.kwargs["headers"] == {}


def test_task_metadata_failure_keeps_worker_ids_usable(conn):
    conn.getresponse.side_effect = [response(WORKER), reply(status=503)]
    workers = paused_workers()
    assert resolve_worker(workers, "abc").port == 5678
    with pytest.raises(ValueError, match="No paused"):
        resolve_worker(workers, "square")
