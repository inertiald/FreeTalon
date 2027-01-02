from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .api import HiveAPIServer
from .config import HiveConfig
from .hive import HiveController
from .security import load_secret, redact_secret


def _request(
    method: str,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 4,
) -> dict[str, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Request failed: {exc}") from exc


def _pid_path(config: HiveConfig) -> Path:
    return config.workspace / "freetalon.pid"


def _base_url(config: HiveConfig) -> str:
    return f"http://{config.host}:{config.port}"


def _load_config(args: argparse.Namespace) -> HiveConfig:
    workspace = Path(args.workspace).expanduser() if getattr(args, "workspace", None) else None
    state_path = Path(args.state_path).expanduser() if getattr(args, "state_path", None) else None
    audit_log = Path(args.audit_log_path).expanduser() if getattr(args, "audit_log_path", None) else None
    token_file = Path(args.token_file).expanduser() if getattr(args, "token_file", None) else None
    kwargs: dict[str, Any] = {}
    if workspace:
        kwargs["workspace"] = workspace
    if state_path:
        kwargs["state_path"] = state_path
    if audit_log:
        kwargs["audit_log_path"] = audit_log
    if token_file:
        kwargs["api_token_file"] = token_file
    if getattr(args, "host", None):
        kwargs["host"] = args.host
    if getattr(args, "port", None):
        kwargs["port"] = args.port
    return HiveConfig(**kwargs)


def cmd_start(args: argparse.Namespace) -> int:
    config = _load_config(args)
    config.ensure_directories()
    pid_path = _pid_path(config)
    if pid_path.exists():
        try:
            os.kill(int(pid_path.read_text(encoding="utf-8").strip()), 0)
            print("already running")
            return 1
        except OSError:
            pid_path.unlink()

    cmd = [sys.executable, "-m", "freetalon.cli"]
    cmd += ["--host", config.host, "--port", str(config.port), "--workspace", str(config.workspace)]
    if config.state_path:
        cmd += ["--state-path", str(config.state_path)]
    if config.audit_log_path:
        cmd += ["--audit-log-path", str(config.audit_log_path)]
    if config.api_token_file:
        cmd += ["--token-file", str(config.api_token_file)]
    cmd += ["serve"]

    stdout_path = config.workspace / "freetalon.out.log"
    stderr_path = config.workspace / "freetalon.err.log"
    with stdout_path.open("a", encoding="utf-8") as out, stderr_path.open("a", encoding="utf-8") as err:
        proc = subprocess.Popen(cmd, start_new_session=True, stdout=out, stderr=err)  # noqa: S603
    pid_path.write_text(str(proc.pid), encoding="utf-8")
    print(f"started pid={proc.pid} host={config.host} port={config.port}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    config = _load_config(args)
    token = load_secret(
        str(config.api_token_file) if config.api_token_file else None,
        config.api_token_env,
    )
    controller = HiveController(config)
    server = HiveAPIServer(controller, token)
    controller.start()
    server.start(config.host, config.port)
    controller.audit.log("api.started", host=config.host, port=config.port, token=redact_secret(token))

    stop = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        while not stop:
            time.sleep(0.25)
    finally:
        server.stop()
        controller.stop()
        pid = _pid_path(config)
        if pid.exists():
            pid.unlink()
    return 0


def _token_from_args(config: HiveConfig, args: argparse.Namespace) -> str:
    if getattr(args, "token", None):
        return str(args.token)
    return load_secret(
        str(config.api_token_file) if config.api_token_file else None,
        config.api_token_env,
    )


def cmd_stop(args: argparse.Namespace) -> int:
    config = _load_config(args)
    pid_path = _pid_path(config)
    if not pid_path.exists():
        print("not running")
        return 1
    try:
        os.kill(int(pid_path.read_text(encoding="utf-8").strip()), signal.SIGTERM)
    except OSError:
        pass
    for _ in range(30):
        if not pid_path.exists():
            print("stopped")
            return 0
        time.sleep(0.1)
    print("stop requested")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config = _load_config(args)
    token = _token_from_args(config, args)
    data = _request("GET", f"{_base_url(config)}/status", token)
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    config = _load_config(args)
    with urllib.request.urlopen(f"{_base_url(config)}/health", timeout=3) as resp:
        print(resp.read().decode("utf-8"))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    config = _load_config(args)
    token = _token_from_args(config, args)
    payload: dict[str, Any] = {"action": args.action}
    if args.action == "echo":
        payload["text"] = args.text
    elif args.action == "sum":
        payload["values"] = [float(x) for x in args.values.split(",") if x.strip()]
    elif args.action == "sleep":
        payload["duration"] = float(args.duration)
    elif args.action == "docker_claw":
        payload["code"] = args.code
        payload["profile"] = args.profile
        payload["timeout"] = args.timeout
    payload["retries"] = args.retries
    payload["backoff_seconds"] = args.backoff
    payload["requires_gpu"] = args.requires_gpu
    data = _request("POST", f"{_base_url(config)}/tasks", token, payload=payload)
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    config = _load_config(args)
    token = _token_from_args(config, args)
    data = _request("POST", f"{_base_url(config)}/tasks/{args.task_id}/cancel", token, payload={})
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def cmd_tasks(args: argparse.Namespace) -> int:
    config = _load_config(args)
    token = _token_from_args(config, args)
    url = f"{_base_url(config)}/tasks"
    if getattr(args, "status_filter", None):
        url += f"?status={args.status_filter}"
    data = _request("GET", url, token)
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def cmd_task(args: argparse.Namespace) -> int:
    config = _load_config(args)
    token = _token_from_args(config, args)
    data = _request("GET", f"{_base_url(config)}/tasks/{args.task_id}", token)
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


def cmd_resources(args: argparse.Namespace) -> int:
    config = _load_config(args)
    token = _token_from_args(config, args)
    data = _request("GET", f"{_base_url(config)}/resources", token)
    print(json.dumps(data, indent=2, sort_keys=True))
    return 0


_GLOBAL_VALUE_FLAGS = frozenset(
    {
        "--host",
        "--port",
        "--workspace",
        "--state-path",
        "--audit-log-path",
        "--token-file",
    }
)


def _find_ops_subcommand_index(argv: list[str]) -> int | None:
    """Return the index of the ``ops`` subcommand if it is the active command.

    Skips recognized global connection flags before the subcommand so
    ``freetalon --port 9001 ops --help`` validates the global flag and then
    forwards ``["--help"]`` verbatim to ``freetalon.fleet.ops_cli.main``.
    """
    i = 0
    n = len(argv)
    while i < n:
        tok = argv[i]
        if tok == "--":
            return None
        if tok in _GLOBAL_VALUE_FLAGS:
            i += 2
            continue
        if any(tok.startswith(flag + "=") for flag in _GLOBAL_VALUE_FLAGS):
            i += 1
            continue
        if tok.startswith("-"):
            return None
        return i if tok == "ops" else None
    return None


def cmd_ops(args: argparse.Namespace) -> int:
    from .fleet.ops_cli import main as ops_main

    ops_args = list(getattr(args, "ops_args", []) or [])
    if ops_args and ops_args[0] == "--":
        ops_args = ops_args[1:]
    return int(ops_main(ops_args))


def _add_connection_args(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    """Attach the global connection flags to a parser.

    Subcommand copies pass ``suppress=True``: their defaults become
    argparse.SUPPRESS, so a flag typed after the subcommand lands in the
    namespace (and wins), while an absent one leaves the value given
    before the subcommand untouched. Without this, ``freetalon serve
    --port 8765`` was a cryptic argparse error.
    """

    def _default(value: Any) -> Any:
        return argparse.SUPPRESS if suppress else value

    parser.add_argument("--host", default=_default("127.0.0.1"))
    parser.add_argument("--port", type=int, default=_default(8765))
    parser.add_argument("--workspace", default=_default(str(Path.home() / "freetalon-workspace")))
    parser.add_argument(
        "--state-path",
        default=_default(str(Path.home() / "freetalon-workspace" / "hive-state.json")),
    )
    parser.add_argument(
        "--audit-log-path",
        default=_default(str(Path.home() / "freetalon-workspace" / "audit.log")),
    )
    parser.add_argument("--token-file", default=_default(None))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="freetalon")
    _add_connection_args(p)

    sub = p.add_subparsers(dest="cmd", required=True)

    _add_connection_args(sub.add_parser("start"), suppress=True)
    _add_connection_args(sub.add_parser("serve"), suppress=True)
    _add_connection_args(sub.add_parser("stop"), suppress=True)
    status_p = sub.add_parser("status")
    _add_connection_args(status_p, suppress=True)
    status_p.add_argument("--token", default=None)
    _add_connection_args(sub.add_parser("health"), suppress=True)

    submit = sub.add_parser("submit")
    _add_connection_args(submit, suppress=True)
    submit.add_argument("--token", default=None)
    submit.add_argument("--action", choices=["echo", "sum", "sleep", "docker_claw"], required=True)
    submit.add_argument("--text", default="")
    submit.add_argument("--values", default="")
    submit.add_argument("--duration", default="0")
    submit.add_argument("--code", default="")
    submit.add_argument("--profile", default="default")
    submit.add_argument("--timeout", type=float, default=30.0)
    submit.add_argument("--retries", type=int, default=0)
    submit.add_argument("--backoff", type=float, default=0.2)
    submit.add_argument("--requires-gpu", action="store_true")

    cancel = sub.add_parser("cancel")
    _add_connection_args(cancel, suppress=True)
    cancel.add_argument("--token", default=None)
    cancel.add_argument("task_id")

    tasks_p = sub.add_parser("tasks")
    _add_connection_args(tasks_p, suppress=True)
    tasks_p.add_argument("--token", default=None)
    tasks_p.add_argument("--status", dest="status_filter", default=None,
                         choices=["queued", "running", "retrying", "succeeded", "failed", "cancelled"])

    task_p = sub.add_parser("task")
    _add_connection_args(task_p, suppress=True)
    task_p.add_argument("--token", default=None)
    task_p.add_argument("task_id")

    resources_p = sub.add_parser("resources")
    _add_connection_args(resources_p, suppress=True)
    resources_p.add_argument("--token", default=None)

    ops_p = sub.add_parser(
        "ops",
        add_help=False,
        help="Run unified fleet/ops/gate operator CLI",
    )
    ops_p.add_argument("ops_args", nargs=argparse.REMAINDER)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    ops_idx = _find_ops_subcommand_index(raw_argv)
    if ops_idx is not None:
        args = parser.parse_args(raw_argv[:ops_idx] + ["ops"])
        args.ops_args = raw_argv[ops_idx + 1 :]
        return cmd_ops(args)
    args = parser.parse_args(raw_argv)
    handlers = {
        "start": cmd_start,
        "serve": cmd_serve,
        "stop": cmd_stop,
        "status": cmd_status,
        "health": cmd_health,
        "submit": cmd_submit,
        "cancel": cmd_cancel,
        "tasks": cmd_tasks,
        "task": cmd_task,
        "resources": cmd_resources,
        "ops": cmd_ops,
    }
    return handlers[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())