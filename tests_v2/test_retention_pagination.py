from __future__ import annotations

import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from localflow.api import create_app
from localflow.cli import _display_host, _endpoint
from localflow.models import TaskCreate, TaskState
from localflow.service import TaskService, _elapsed
from localflow.settings import (
    ExecutionSettings,
    LoggingSettings,
    RetentionSettings,
    ServerSettings,
    Settings,
    validate_deployment,
)
from localflow.storage import Store


class NoopExecutor:
    pass


def _draft(root: Path, name: str) -> TaskCreate:
    return TaskCreate(name=name, working_directory=str(root), command=["true"])


def test_endpoint_formats_ipv4_and_ipv6() -> None:
    assert _endpoint("http", "127.0.0.1", 1234) == "http://127.0.0.1:1234"
    assert _endpoint("https", "::1", 443) == "https://[::1]:443"


def test_wildcard_listener_displays_preferred_lan_address(monkeypatch) -> None:
    monkeypatch.setattr("localflow.cli._preferred_lan_ipv4", lambda: "192.168.20.31")
    assert _display_host("0.0.0.0") == "192.168.20.31"
    assert _display_host("127.0.0.1") == "127.0.0.1"


def test_expiration_reclaims_output_but_preserves_batch_result_and_events(root: Path) -> None:
    store = Store(root / "runtime" / "localflow.db")
    now = datetime.now(UTC)
    (old,), _ = store.create_batch("batch", "simulation", {"test": 1}, [("old", _draft(root, "old"))])
    recent = store.create_task("recent", _draft(root, "recent"))
    active = store.create_task("active", _draft(root, "active"))
    store.transition(
        old.id,
        [TaskState.QUEUED],
        TaskState.FAILED,
        ended_at=(now - timedelta(days=10)).isoformat(),
        exit_code=23,
    )
    store.acknowledge(old.id, "admin")
    owned_events = store.events_after(0)
    store.transition(
        recent.id,
        [TaskState.QUEUED],
        TaskState.SUCCEEDED,
        ended_at=(now - timedelta(days=2)).isoformat(),
        exit_code=0,
    )
    for task_id in (old.id, recent.id, active.id):
        path = root / "logs" / task_id / "output.log"
        path.parent.mkdir(parents=True)
        path.write_text("log", encoding="utf-8")
        descriptor = root / "runtime" / "instances" / f"{task_id}.json"
        descriptor.parent.mkdir(parents=True, exist_ok=True)
        descriptor.write_text("{}", encoding="utf-8")
    project_output = root / "logs" / old.id / "simulation-report.txt"
    project_output.write_text("preserve", encoding="utf-8")
    service = TaskService(
        root,
        store,
        NoopExecutor(),  # type: ignore[arg-type]
        retention=RetentionSettings(task_days=5),
    )
    result = service.maintain(now)
    assert result == {"reclaimed_logs": 1}
    assert project_output.read_text() == "preserve"
    assert not (project_output.parent / "output.log").exists()
    old_record = store.get_task(old.id)
    assert old_record.state == TaskState.FAILED and old_record.exit_code == 23
    assert old_record.log_reclaimed and old_record.log_size == 0
    assert store.get_batch("batch")["task_ids"] == [old.id]
    assert store.is_acknowledged(old.id, "admin")
    assert store.events_after(0)[:len(owned_events)] == owned_events
    assert store.get_task(recent.id).state == TaskState.SUCCEEDED
    assert store.get_task(active.id).state == TaskState.QUEUED
    assert (root / "logs" / recent.id / "output.log").exists()
    assert (root / "logs" / active.id / "output.log").exists()
    assert not (root / "runtime" / "instances" / f"{old.id}.json").exists()
    assert (root / "runtime" / "instances" / f"{recent.id}.json").exists()
    assert (root / "runtime" / "instances" / f"{active.id}.json").exists()
    assert service.maintain(now) == {"reclaimed_logs": 0}
    store.close()

    app = create_app(root, settings=Settings(server=ServerSettings(anonymous_access="readonly")),
                     start_scheduler=False)
    with TestClient(app) as reader:
        detail = reader.get("/api/v1/tasks/old").json()
        assert detail["exit_code"] == 23 and detail["log_reclaimed"] is True
        assert detail["log_path"] is None
        assert detail["output_integrity"] == {"complete": False, "reason": "reclaimed"}
        assert reader.get("/api/v1/tasks/old/logs/download").status_code == 410
        assert reader.get("/api/v1/batches/batch").json()["task_ids"] == [old.id]


def test_total_task_log_quota_removes_oldest_terminal_log(root: Path) -> None:
    store = Store(root / "runtime" / "localflow.db")
    now = datetime.now(UTC)
    for index, task_id in enumerate(("older", "newer")):
        task = store.create_task(task_id, _draft(root, task_id))
        store.transition(
            task.id,
            [TaskState.QUEUED],
            TaskState.SUCCEEDED,
            ended_at=(now - timedelta(minutes=2 - index)).isoformat(),
            exit_code=0,
            log_size=700000,
        )
        output = root / "logs" / task_id / "output.log"
        output.parent.mkdir(parents=True)
        output.write_bytes(b"x" * 700000)
    service = TaskService(
        root,
        store,
        NoopExecutor(),  # type: ignore[arg-type]
        retention=RetentionSettings(task_days=30),
        logging_settings=LoggingSettings(task_file_mb=1, task_total_mb=1),
    )
    service.maintain(now)
    assert not (root / "logs" / "older").exists()
    assert (root / "logs" / "newer" / "output.log").exists()
    assert store.get_task("older").log_reclaimed
    assert not store.get_task("newer").log_reclaimed
    store.close()


def test_low_space_only_reclaims_finished_logs_and_resumes_pending_cleanup(root: Path, monkeypatch) -> None:
    database = root / "runtime" / "localflow.db"
    store = Store(database)
    now = datetime.now(UTC)
    for name in ("pending", "finished", "queued", "running", "missing"):
        store.create_task(name, _draft(root, name))
        if name in {"finished", "pending", "missing"}:
            store.transition(name, [TaskState.QUEUED], TaskState.SUCCEEDED, ended_at=now.isoformat())
        elif name == "running":
            store.transition(name, [TaskState.QUEUED], TaskState.RUNNING)
        if name != "missing":
            output = root / "logs" / name / "output.log"
            output.parent.mkdir(parents=True)
            output.write_bytes(b"output")
    store.update_log_cleanup("pending", "pending")
    (root / "logs" / "pending" / "output.log").unlink()
    store.close()

    class DiskUsage:
        free = 1

    monkeypatch.setattr("localflow.service.shutil.disk_usage", lambda _path: DiskUsage())
    store = Store(database)
    service = TaskService(root, store, NoopExecutor())  # type: ignore[arg-type]
    assert service.maintain(now) == {"reclaimed_logs": 2}
    for name in ("finished", "pending"):
        assert store.get_task(name).log_reclaimed
        assert not (root / "logs" / name / "output.log").exists()
    for name in ("queued", "running"):
        assert not store.get_task(name).log_reclaimed
        assert (root / "logs" / name / "output.log").is_file()
    assert not store.get_task("missing").log_reclaimed
    store.close()


def test_legacy_database_migrates_without_changing_existing_history(root: Path) -> None:
    database = root / "runtime" / "localflow.db"
    store = Store(database)
    store.create_batch("existing", "simulation", {}, [("case", _draft(root, "case"))])
    store.transition("case", [TaskState.QUEUED], TaskState.FAILED,
                     ended_at=datetime.now(UTC).isoformat(), exit_code=11)
    store.close()
    with sqlite3.connect(database) as legacy:
        legacy.execute("DROP INDEX tasks_retained_logs")
        legacy.execute("ALTER TABLE tasks DROP COLUMN log_cleanup")

    store = Store(database)
    record = store.get_task("case")
    assert record.exit_code == 11 and not record.log_reclaimed
    assert store.get_batch("existing")["task_ids"] == ["case"]
    store.close()


def test_history_capacity_rejects_new_submissions_but_records_existing_result(admin, root: Path) -> None:
    store = admin.app.state.store
    draft = _draft(root, "accepted")
    task_id = admin.post("/api/v1/tasks", json=draft.model_dump(mode="json")).json()["task_id"]
    batch_payload = {"configuration": {"plugin": "command", **draft.model_dump(mode="json")}}
    batch_key = {"Idempotency-Key": "accepted"}
    batch = admin.post("/api/v1/runs", json=batch_payload, headers=batch_key)
    assert batch.status_code == 202
    with sqlite3.connect(store.path) as conn:
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
    # Simulate reaching the admission reserve without filling the machine disk.
    store._history_page_limit = pages
    refused = admin.post("/api/v1/tasks", json=draft.model_dump(mode="json"))
    assert refused.status_code == 507
    assert "logging.database_mb" in refused.json()["detail"]
    assert admin.post("/api/v1/runs", json=batch_payload).status_code == 507
    replay = admin.post("/api/v1/runs", json=batch_payload, headers=batch_key)
    assert replay.json() == batch.json()
    store.transition(task_id, [TaskState.QUEUED], TaskState.FAILED,
                     ended_at=datetime.now(UTC).isoformat(), exit_code=2)
    assert admin.get(f"/api/v1/tasks/{task_id}").json()["exit_code"] == 2
    assert {item["id"] for item in admin.get("/api/v1/tasks").json()["items"]} == {
        task_id, *batch.json()["task_ids"],
    }


def test_retained_log_budget_does_not_artificially_cap_concurrency() -> None:
    settings = Settings(
        execution=ExecutionSettings(max_concurrency=4096),
        logging=LoggingSettings(task_file_mb=100, task_total_mb=1),
    )
    assert settings.execution.effective_max_concurrency == 4096


def test_legacy_auto_concurrency_upgrades_to_unlimited() -> None:
    assert ExecutionSettings().max_concurrency == "unlimited"
    assert ExecutionSettings().effective_max_concurrency is None
    assert ExecutionSettings(max_concurrency="auto").effective_max_concurrency is None
    assert ExecutionSettings(max_concurrency=4096).effective_max_concurrency == 4096
    with pytest.raises(ValueError, match="max_concurrency"):
        ExecutionSettings(max_concurrency=4097)


def test_log_expiration_defaults_to_three_days_with_legacy_configuration_name() -> None:
    retention = RetentionSettings()
    assert retention.task_days == 3
    assert retention.log_days is None
    assert retention.event_days is None


def test_task_api_cursor_is_stable_and_rejects_invalid_cursor(
    admin: TestClient, root: Path
) -> None:
    ids = []
    for name in ("one", "two", "three"):
        response = admin.post(
            "/api/v1/tasks",
            json={"name": name, "working_directory": str(root), "command": ["true"]},
        )
        ids.append(response.json()["task_id"])
    first = admin.get("/api/v1/tasks?limit=2").json()
    assert [item["id"] for item in first["items"]] == list(reversed(ids[1:]))
    assert first["next_cursor"]
    admin.post(
        "/api/v1/tasks",
        json={"name": "new", "working_directory": str(root), "command": ["true"]},
    )
    second = admin.get(
        "/api/v1/tasks", params={"limit": 2, "cursor": first["next_cursor"]}
    ).json()
    assert [item["id"] for item in second["items"]] == [ids[0]]
    assert admin.get("/api/v1/tasks?cursor=not-base64").status_code == 422


def test_lan_binding_allows_direct_http_and_validates_optional_tls(tmp_path: Path) -> None:
    settings = Settings(server=ServerSettings(bind="0.0.0.0"))
    validate_deployment(settings)
    settings.server.tls_certfile = str(tmp_path / "missing-cert.pem")
    with pytest.raises(ValueError, match="configured TLS"):
        validate_deployment(settings)
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("test", encoding="ascii")
    key.write_text("test", encoding="ascii")
    valid = Settings(
        server=ServerSettings(
            bind="0.0.0.0",
            tls_certfile=str(cert),
            tls_keyfile=str(key),
            trusted_proxies=["127.0.0.1/32"],
        )
    )
    validate_deployment(valid)
    valid.server.trusted_proxies = ["not-a-network"]
    with pytest.raises(ValueError, match="invalid trusted proxy"):
        validate_deployment(valid)


def test_elapsed_time_uses_monotonic_clock_even_if_wall_start_is_in_future(root: Path) -> None:
    store = Store(root / "runtime" / "localflow.db")
    task = store.create_task("clock", _draft(root, "clock"))
    store.transition(
        task.id,
        [TaskState.QUEUED],
        TaskState.RUNNING,
        started_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
        started_monotonic=time.monotonic() - 5,
    )
    elapsed = _elapsed(store.get_task(task.id))
    assert elapsed is not None and 4.9 <= elapsed < 6
    store.close()
