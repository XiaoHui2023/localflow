from __future__ import annotations

import asyncio
import json
import sys
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from localflow.api import create_app
from localflow.models import TaskState
from localflow.service import TaskService
from localflow.settings import ExecutionSettings, Settings
from localflow.storage import Store


def wait_for_state(client, task_ids, state):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        states = [client.get(f"/api/v1/tasks/{task_id}").json()["state"] for task_id in task_ids]
        if all(item == state for item in states):
            return
        time.sleep(0.05)
    pytest.fail(f"Expected {state} for {task_ids}, got {states}")


@pytest.mark.parametrize("global_limit", ["unlimited", 5])
def test_file_concurrency_is_shared_across_submissions(root, global_limit):
    app = create_app(root, settings=Settings(execution=ExecutionSettings(
        backend="subprocess", max_concurrency=global_limit,
    )))
    with TestClient(app) as client:
        key = (root / "secrets/web-admin-key").read_text().strip()
        session = client.post("/api/v1/auth/local-sessions", json={"key": key})
        client.headers.update({"Origin": "http://testserver", "X-CSRF-Token": session.json()["csrf_token"]})
        document = {
            "plugin": "command",
            "name": "same-name",
            "working_directory": str(root),
            "command": [
                sys.executable, "-c",
                "import time\nfrom pathlib import Path\n"
                "while not Path('release').exists(): time.sleep(0.02)",
            ],
        }
        for name, extra in [
            ("a", {"max_concurrency": 1}),
            ("b", {"max_concurrency": 2}),
            ("free", {}),
        ]:
            (root / f"config/{name}.json").write_text(json.dumps({**document, **extra}))

        def submit(name):
            response = client.post(f"/api/v1/config/files/{name}.json/runs", json={})
            assert response.status_code == 202, response.text
            return response.json()["task_ids"][0]

        try:
            first = submit("a")
            waiting = submit("a")
            b_jobs = [submit("b") for _ in range(3)]
            free = [submit("free") for _ in range(3)]
            active_free = free if global_limit == "unlimited" else free[:2]
            wait_for_state(client, [first, *b_jobs[:2], *active_free], "running")
            for task_id in [waiting, b_jobs[2], *free[len(active_free):]]:
                assert client.get(f"/api/v1/tasks/{task_id}").json()["state"] == "queued"
            blockers = client.get(f"/api/v1/tasks/{waiting}").json()["blocked_by"]
            assert blockers == [first]
        finally:
            (root / "release").touch()
        wait_for_state(client, [first, waiting, *b_jobs, *free], "succeeded")


def test_configuration_run_rejects_invalid_limit(admin, root):
    document = {"plugin": "command", "name": "limited", "working_directory": ".", "command": ["echo", "ok"]}
    path = root / "config/limit.json"
    for invalid in (0, -1, True, 1.5, "2", "auto", 4097):
        path.write_text(json.dumps({**document, "max_concurrency": invalid}))
        response = admin.post("/api/v1/config/files/limit.json/runs", json={})
        assert response.status_code == 422
        assert "max_concurrency" in response.text


@pytest.mark.asyncio
async def test_reopened_store_counts_stopping_tasks_from_earlier_batches(admin, root):
    path = root / "config/limit.json"
    document = {
        "plugin": "command", "name": "limited", "working_directory": ".",
        "command": ["echo", "ok"], "max_concurrency": 1,
    }
    path.write_text(json.dumps(document))
    ids = []
    for _ in range(2):
        response = admin.post("/api/v1/config/files/limit.json/runs", json={})
        assert response.status_code == 202, response.text
        ids.extend(response.json()["task_ids"])
    first, waiting = ids
    database = root / "runtime/localflow.db"
    with_store = admin.app.state.store
    assert with_store.transition(first, [TaskState.QUEUED], TaskState.STOPPING)

    reopened = Store(database)
    service = TaskService(root, reopened, admin.app.state.tasks.executor)
    service._start = AsyncMock()
    try:
        await service._schedule()
        queued = reopened.get_task(waiting)
        assert queued.state == TaskState.QUEUED
        assert queued.blocked_by == [first]
        assert reopened.transition(first, [TaskState.STOPPING], TaskState.CANCELLED)
        await service._schedule()
        await asyncio.sleep(0)
        assert reopened.get_task(waiting).state == TaskState.STARTING
        service._start.assert_awaited_once_with(waiting)
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_verification_shares_tag_capacity_and_serializes_a_case(admin, root):
    config = root / "config/verification/limited.json"
    document = {
        "plugin": "verification", "working_directory": ".", "command": "echo ready",
        "case_names": ["alpha", "beta", "gamma"], "max_concurrency": 2,
        "labels": ["module", "regression"],
    }

    def submit(cases, counts, labels):
        config.write_text(json.dumps({**document, "labels": labels}))
        response = admin.post("/api/v1/config/files/verification/limited.json/runs", json={
            "inputs": {"cases": cases, "case_runs": counts},
        })
        assert response.status_code == 202, response.text
        return response.json()["task_ids"]

    alpha_ids = submit(["alpha"], {"alpha": 2}, ["module", "regression"])
    beta, = submit(["beta"], {"beta": 1}, ["regression", "module"])
    gamma, = submit(["gamma"], {"gamma": 1}, ["module", "other"])
    same_group, = submit(["gamma"], {"gamma": 1}, ["module", "regression"])
    service = admin.app.state.tasks
    service.max_concurrency = None
    service._start = AsyncMock()
    await service._schedule()
    await asyncio.sleep(0)

    alpha = [service.store.get_task(task_id) for task_id in alpha_ids]
    active, = [task for task in alpha if task.state == TaskState.STARTING]
    waiting, = [task for task in alpha if task.state == TaskState.QUEUED]
    assert active.id in waiting.blocked_by
    assert waiting.blocked_keys
    assert service.store.get_task(beta).state == TaskState.STARTING
    assert service.store.get_task(gamma).state == TaskState.STARTING
    queued = service.store.get_task(same_group)
    assert queued.state == TaskState.QUEUED
    assert set(queued.blocked_by) == {active.id, beta}
    assert queued.blocked_keys == []
