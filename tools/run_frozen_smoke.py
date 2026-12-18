#!/usr/bin/env python3
"""对冻结产物执行跨目录、无源码依赖的代表性任务闭环。"""

from __future__ import annotations

import argparse
import base64
import http.cookiejar
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import suppress
from pathlib import Path


def request(opener, url: str, method: str = "GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    with opener.open(req, timeout=5) as response:
        return response.status, response.read()


def wait_for(predicate, timeout: float, message: str):
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except (OSError, urllib.error.URLError, ValueError) as exc:
            last_error = exc
        time.sleep(0.2)
    raise RuntimeError(f"{message}; last error: {last_error}")


def check_configuration_concurrency(opener, endpoint, root, isolated, headers):
    release = isolated / "configuration-release"
    document = {
        "plugin": "command",
        "name": "configuration concurrency smoke",
        "working_directory": str(root),
        "command": ["/usr/bin/python3", "-c",
                    "import sys, time\nfrom pathlib import Path\n"
                    "while not Path(sys.argv[1]).exists(): time.sleep(0.05)", str(release)],
    }

    def submit(name):
        _, body = request(opener, endpoint + f"/api/v1/config/files/{name}.json/runs",
                          "POST", {}, headers)
        return json.loads(body)["task_ids"][0]

    def task(task_id):
        _, body = request(opener, endpoint + f"/api/v1/tasks/{task_id}")
        return json.loads(body)

    for name in ("a", "b"):
        (root / f"config/concurrency-smoke-{name}.json").write_text(
            json.dumps({**document, "labels": ["shared"], "max_concurrency": 1}), encoding="utf-8"
        )
    try:
        first = submit("concurrency-smoke-a")
        waiting = submit("concurrency-smoke-a")
        other = submit("concurrency-smoke-b")
        wait_for(
            lambda: task(first)["state"] == task(other)["state"] == "running"
            and task(waiting)["state"] == "queued"
            and task(waiting)["blocked_by"] == [first],
            15, "configuration concurrency did not isolate two files",
        )
        other_file = root / "config/concurrency-smoke-a.json"
        other_file.write_text(
            json.dumps({**document, "labels": ["independent"], "max_concurrency": 1}),
            encoding="utf-8",
        )
        other_tag = submit("concurrency-smoke-a")
        wait_for(lambda: task(other_tag)["state"] == "queued", 15,
                 "global capacity did not count the existing tasks")
    finally:
        release.touch()
    wait_for(
        lambda: all(task(task_id)["state"] == "succeeded" for task_id in (first, waiting, other, other_tag)),
        15, "configuration concurrency did not refill the released slot",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--bundle-root", type=Path)
    args = parser.parse_args()
    binary = args.binary.resolve()
    if not binary.is_file():
        raise SystemExit(f"binary not found: {binary}")

    with tempfile.TemporaryDirectory(prefix="localflow-frozen-") as folder:
        isolated = Path(folder)
        if args.bundle_root is None:
            root = isolated / "bundle"
            root.mkdir()
            copied_binary = root / binary.name
            shutil.copy2(binary, copied_binary)
            copied_binary.chmod(0o755)
            binary = copied_binary
        else:
            root = args.bundle_root.resolve()
            if binary.parent != root:
                raise SystemExit("--binary must be directly inside --bundle-root")
        state_root = isolated / "instance-state"
        command = [binary, "--workspace", root, "--data", state_root]
        clean_env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"PYTHONPATH", "PYTHONHOME", "LOCALFLOW_WEB_DIST"}
        }
        # Exercise login resolution with a disposable account environment.
        # Runner dotfiles are not part of the release fixture.
        smoke_home = isolated / "home"
        smoke_home.mkdir()
        clean_env.update(HOME=str(smoke_home), SHELL="/bin/bash")
        probe = subprocess.run(
            command,
            cwd=isolated,
            env={**clean_env, "LOCALFLOW_STARTUP_PROBE": "1"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        endpoints = re.findall(r"https?://[^\s]+", probe.stdout)
        if probe.returncode != 0 or not endpoints:
            raise RuntimeError(
                "frozen executable did not print its startup endpoint:\n"
                f"{probe.stdout}{probe.stderr}"
            )
        startup_host = urllib.parse.urlsplit(endpoints[-1]).hostname
        try:
            startup_address = ipaddress.ip_address(startup_host or "")
        except ValueError as exc:
            raise RuntimeError(f"invalid startup endpoint: {endpoints[-1]}") from exc
        if (
            startup_address.is_loopback
            or startup_address.is_unspecified
            or not startup_address.is_private
        ):
            raise RuntimeError(
                f"startup endpoint is not a copyable private LAN address: {endpoints[-1]}"
            )
        config = root / "config.yaml"
        config.write_text(
            "server:\n  bind: 127.0.0.1\n  port: 0\n"
            "execution:\n  backend: subprocess\n  max_concurrency: 2\n"
            "retention:\n  cleanup_interval_seconds: 10\n",
            encoding="utf-8",
        )

        help_result = subprocess.run(
            [binary, "--help"],
            cwd=isolated,
            env=clean_env,
            capture_output=True,
            text=True,
        )
        if (
            help_result.returncode != 0
            or "--workspace" not in help_result.stdout
            or "--data" not in help_result.stdout
            or "--config-root" in help_result.stdout
            or "--state-dir" in help_result.stdout
        ):
            raise RuntimeError("frozen executable does not expose the canonical path contract")
        rejected = subprocess.run(
            [binary, "serve"], cwd=isolated, env=clean_env, capture_output=True, text=True
        )
        if rejected.returncode == 0:
            raise RuntimeError("frozen executable accepted an unsupported subcommand")

        log_path = isolated / "server.log"
        with log_path.open("wb") as log:
            process = subprocess.Popen(
                command,
                cwd=isolated,
                env=clean_env,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        stopped_explicitly = False
        try:
            endpoint = wait_for(
                lambda: (
                    (state_root / "runtime" / "port").read_text(encoding="ascii").strip()
                    if (state_root / "runtime" / "port").is_file()
                    else None
                ),
                30,
                "server did not publish its endpoint",
            )
            cookies = http.cookiejar.CookieJar()
            opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookies))
            status, page = request(opener, endpoint + "/")
            if status != 200 or b'<div id="root">' not in page:
                raise RuntimeError("embedded frontend was not served")

            key = (root / "secrets" / "web-admin-key").read_text(
                encoding="ascii"
            ).strip()
            _, login_body = request(
                opener, endpoint + "/api/v1/auth/local-sessions", "POST", {"key": key}
            )
            csrf = json.loads(login_body)["csrf_token"]
            headers = {"Origin": endpoint, "X-CSRF-Token": csrf}
            payload = {
                "name": "frozen-release-smoke",
                "labels": ["release", "frozen"],
                "working_directory": str(isolated),
                "command": "mkdir -p frozen-cwd && printf 'LOCALFLOW_FROZEN_OK\\n' > frozen-cwd/marker.txt && cat frozen-cwd/marker.txt",
                "mutex_keys": ["release-smoke"],
                "custom": {"artifact": binary.name},
            }
            _, task_body = request(opener, endpoint + "/api/v1/tasks", "POST", payload, headers)
            task_id = json.loads(task_body)["task_id"]

            def completed():
                _, value = request(opener, endpoint + f"/api/v1/tasks/{task_id}")
                task = json.loads(value)
                if task["state"] in {"failed", "cancelled", "lost"}:
                    log = state_root / "logs" / task_id / "output.log"
                    tail = ""
                    if log.is_file():
                        with log.open("rb") as output:
                            output.seek(max(0, log.stat().st_size - 4096))
                            tail = output.read().decode(errors="replace")
                    raise RuntimeError(f"frozen smoke task ended as {task['state']}: {tail}")
                return task if task["state"] == "succeeded" else None

            completed_task = wait_for(completed, 30, "frozen smoke task did not succeed")
            if completed_task.get("output_integrity", {}).get("complete") is not True:
                raise RuntimeError("frozen task does not expose complete capture health")
            check_configuration_concurrency(opener, endpoint, root, isolated, headers)

            _, log_body = request(opener, endpoint + f"/api/v1/tasks/{task_id}/logs")
            output = base64.b64decode(json.loads(log_body)["data"])
            if b"LOCALFLOW_FROZEN_OK" not in output:
                raise RuntimeError("task output marker is missing")
            _, downloaded = request(opener, endpoint + f"/api/v1/tasks/{task_id}/logs/download")
            if downloaded != (state_root / "logs" / task_id / "output.log").read_bytes():
                raise RuntimeError("frozen raw-log download differs from saved bytes")
            if not (isolated / "frozen-cwd" / "marker.txt").is_file():
                raise RuntimeError("relative task output did not use the configured working directory")
            if (root / "frozen-cwd").exists():
                raise RuntimeError("relative task output escaped into the LocalFlow root")

            with sqlite3.connect(state_root / "runtime" / "localflow.db") as database:
                database.execute(
                    "UPDATE tasks SET ended_at=? WHERE id=?", ("2000-01-01T00:00:00+00:00", task_id)
                )

            def reclaimed():
                task = completed()
                return task if task and task.get("log_reclaimed") else None

            retained = wait_for(reclaimed, 20, "frozen task log was not reclaimed")
            if retained["exit_code"] != 0 or retained["log_size"] != 0:
                raise RuntimeError("frozen task result was lost when reclaiming output")
            if (state_root / "logs" / task_id / "output.log").exists():
                raise RuntimeError("frozen task log was marked reclaimed but remains on disk")
            try:
                request(opener, endpoint + f"/api/v1/tasks/{task_id}/logs/download")
            except urllib.error.HTTPError as exc:
                if exc.code != 410:
                    raise
            else:
                raise RuntimeError("frozen task offered a reclaimed log for download")

            make_project = isolated / "external-make-project"
            make_project.mkdir()
            (make_project / "required.txt").write_text("PROJECT", encoding="utf-8")
            (make_project / "Makefile").write_text(
                ".PHONY: all\n"
                "all: required.txt\n"
                "\t@mkdir -p generated\n"
                "\t@printf '%s' \"$$PWD\" > generated/cwd.txt\n"
                "\t@cp required.txt generated/copied.txt\n",
                encoding="utf-8",
            )
            relative_make_project = os.path.relpath(make_project, root)
            run_payload = {
                "configuration": {
                    "plugin": "verification",
                    "case_names": ["case-a"],
                    "working_directory": relative_make_project,
                    "command": "make all",
                },
                "inputs": {"cases": ["case-a"], "seed": 7},
            }
            _, plan_body = request(
                opener, endpoint + "/api/v1/runs/plan", "POST", run_payload, headers
            )
            make_plan = json.loads(plan_body)
            if make_plan["items"][0]["working_directory"] != str(make_project.resolve()):
                raise RuntimeError("relative Make cwd was not frozen in the plan")
            _, run_body = request(
                opener, endpoint + "/api/v1/runs", "POST", run_payload, headers
            )
            make_task_id = json.loads(run_body)["task_ids"][0]

            def make_completed():
                _, value = request(opener, endpoint + f"/api/v1/tasks/{make_task_id}")
                task = json.loads(value)
                if task["state"] in {"failed", "cancelled", "lost"}:
                    raise RuntimeError(f"frozen Make task ended as {task['state']}")
                return task if task["state"] == "succeeded" else None

            make_task = wait_for(make_completed, 30, "frozen Make task did not succeed")
            if make_task["working_directory"] != str(make_project.resolve()):
                raise RuntimeError("Make task snapshot differs from its plan")
            if (make_project / "generated" / "cwd.txt").read_text(
                encoding="utf-8"
            ) != str(make_project.resolve()):
                raise RuntimeError("GNU Make CURDIR differs from the configured directory")
            if (make_project / "generated" / "copied.txt").read_text(
                encoding="utf-8"
            ) != "PROJECT":
                raise RuntimeError("GNU Make prerequisite resolved outside the project")
            if (root / "generated").exists():
                raise RuntimeError("GNU Make side effect escaped into the LocalFlow root")
            if (root / "runtime").exists() or (root / "logs").exists():
                raise RuntimeError("instance state polluted the shared configuration root")

            # Exercise the dynamically imported scanner in the final binary.
            # A successful process must retain the first file's business error.
            result_payload = {
                "configuration": {
                    "plugin": "verification", "case_names": ["case-a"],
                    "working_directory": str(make_project),
                    "command": ["/bin/sh", "-c",
                                "printf 'UVM Report Summary\\nUVM_ERROR : 3\\nUVM_FATAL : 0\\n' > first.log; "
                                "printf 'UVM Report Summary\\nUVM_ERROR : 0\\nUVM_FATAL : 0\\n' > second.log"],
                    "run_logs": ["first.log", "second.log"],
                },
                "inputs": {"cases": ["case-a"], "seed": 7},
            }
            _, result_body = request(opener, endpoint + "/api/v1/runs", "POST", result_payload, headers)
            result_id = json.loads(result_body)["task_ids"][0]

            def finished_task(identity):
                _, body = request(opener, endpoint + f"/api/v1/tasks/{identity}")
                value = json.loads(body)
                return value if value.get("ended_at") else None

            result_task = wait_for(lambda: finished_task(result_id), 30, "frozen result task did not finish")
            if result_task["exit_code"] != 0 or result_task["status"]["key"] != "error":
                raise RuntimeError(f"frozen multi-file result was misclassified: {result_task['status']}")

            _, capture_body = request(opener, endpoint + "/api/v1/tasks", "POST", {
                "name": "frozen-complete-capture", "working_directory": str(isolated),
                "command": ["/bin/sh", "-c", "dd if=/dev/zero bs=1048576 count=101 2>/dev/null; printf '\\nFROZEN_CAPTURE_LAST\\n'"],
            }, headers)
            capture_id = json.loads(capture_body)["task_id"]
            capture = wait_for(lambda: finished_task(capture_id), 60, "frozen large capture did not finish")
            if (capture["exit_code"] != 0 or capture["log_size"] <= 100 * 1024 * 1024
                    or capture.get("output_integrity", {}).get("complete") is not True):
                raise RuntimeError("frozen default capture is capped or incomplete")
            _, tail_body = request(opener, endpoint + f"/api/v1/tasks/{capture_id}/logs?offset={capture['log_size'] - 65536}&limit=65536")
            if b"FROZEN_CAPTURE_LAST" not in base64.b64decode(json.loads(tail_body)["data"]):
                raise RuntimeError("frozen capture lost the decisive tail after 100 MiB")
            pid_file = state_root / "runtime" / "localflow.pid"
            controller_pid = int(pid_file.read_text(encoding="ascii").strip())
            for protected_signal in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                os.killpg(process.pid, protected_signal)
                time.sleep(0.2)
                try:
                    os.kill(controller_pid, 0)
                except ProcessLookupError as exc:
                    raise RuntimeError(
                        f"controller exited on protected signal {protected_signal}"
                    ) from exc
                status, _ = request(opener, endpoint + "/api/v1/system/status")
                if status != 200:
                    raise RuntimeError(
                        f"controller stopped serving after protected signal {protected_signal}"
                    )
            child_pid_file = isolated / "protected-child.pid"
            long_payload = {
                "name": "shutdown-cleanup-smoke",
                "labels": ["release", "shutdown"],
                "working_directory": str(isolated),
                "command": [
                    "/bin/sh",
                    "-c",
                    "trap '' INT TERM; echo $$ > protected-child.pid; while :; do sleep 1; done",
                ],
                "stop": {
                    "actions": [
                        {"type": "signal", "signal": "SIGINT", "timeout_seconds": 0.2},
                        {"type": "signal", "signal": "SIGTERM", "timeout_seconds": 0.2},
                    ]
                },
            }
            request(opener, endpoint + "/api/v1/tasks", "POST", long_payload, headers)
            child_pid = int(
                wait_for(
                    lambda: child_pid_file.read_text(encoding="ascii").strip()
                    if child_pid_file.is_file()
                    else None,
                    30,
                    "protected child did not start",
                )
            )
            service_log_root = state_root / "logs" / "service"
            shutil.rmtree(service_log_root)
            # Preserve the client event stream through the process-exit assertion.
            with opener.open(endpoint + "/api/v1/events", timeout=5) as events:
                if events.status != 200 or events.headers.get_content_type() != "text/event-stream":
                    raise RuntimeError("shutdown test could not establish the event stream")
                shutdown_status, shutdown_body = request(
                    opener, endpoint + "/api/v1/system/shutdown", "POST", headers=headers,
                )
                if shutdown_status != 202 or json.loads(shutdown_body) != {"status": "stopping"}:
                    raise RuntimeError("administrator shutdown endpoint was not accepted")
                wait_for(
                    lambda: not Path(f"/proc/{controller_pid}").exists(), 90,
                    "controller PID remained with an open event stream",
                )
            address = urllib.parse.urlsplit(endpoint)
            try:
                connection = socket.create_connection((address.hostname, address.port), timeout=1)
            except ConnectionRefusedError:
                pass
            else:
                connection.close()
                raise RuntimeError("controller listener remained reachable after shutdown")
            if process.poll() is None:
                process.wait(timeout=5)
            stopped_explicitly = True
            if process.returncode not in {0, -signal.SIGHUP}:
                raise RuntimeError(f"onefile wrapper returned {process.returncode}")
            if Path(f"/proc/{child_pid}").exists():
                raise RuntimeError(f"task process remained after controller shutdown: {child_pid}")
            if pid_file.exists():
                raise RuntimeError("controller PID file remained after shutdown")
            service_log = service_log_root / "service.log"
            if not service_log.is_file() or "LocalFlow stopped" not in service_log.read_text(
                encoding="utf-8", errors="replace"
            ):
                raise RuntimeError("service logging did not recover during shutdown")
            controller_output = log_path.read_text(encoding="utf-8", errors="replace")
            if "Logging error" in controller_output or "No such file or directory" in controller_output:
                raise RuntimeError("service log failure escaped into controller shutdown")
            print(f"frozen release smoke passed: {binary} task={task_id} cleanup_pid={child_pid}")
        finally:
            if not stopped_explicitly:
                pid_file = state_root / "runtime" / "localflow.pid"
                if pid_file.is_file():
                    with suppress(ProcessLookupError, ValueError):
                        os.kill(
                            int(pid_file.read_text(encoding="ascii").strip()), signal.SIGUSR1
                        )
                else:
                    process.kill()
                if process.poll() is None:
                    try:
                        process.wait(timeout=90)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)
            if process.returncode not in {0, -signal.SIGHUP}:
                print(log_path.read_text(encoding="utf-8", errors="replace"))
                raise RuntimeError(f"server exited with {process.returncode}")


if __name__ == "__main__":
    main()
