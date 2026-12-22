"""Server-side `harness task` commands for inspecting and controlling background tasks."""

from __future__ import annotations

import argparse
import json
import re
import shlex

from harness.storage.sqlite import NotFound

TASK_GUIDANCE = """Background shell tasks are managed with `bash` parameters and standalone `harness task` commands.
- For long-running commands that finish on their own (builds, tests, downloads), pass `wait_seconds` (e.g. 10) to `bash`. If still running, it detaches to the background and returns a `task_id`; the system automatically notifies and wakes you when it finishes, so do not poll in a sleep loop.
- For persistent services (dev servers, VPN daemons, tunnels), pass `daemon: true` to `bash`. Daemon tasks survive Mini Harness restarts until explicitly stopped.
- Manage tasks with: `harness task list`, `harness task status TASK_ID`, `harness task logs TASK_ID [--tail N]`, or `harness task kill TASK_ID`."""

_INVOCATION = re.compile(r"\A(?:harness|'harness'|\"harness\")[ \t]+(?:task|'task'|\"task\")(?=$|[^\w./-])")


class _Parser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        self._help_message = message

    def error(self, message):
        raise ValueError(message)

    def exit(self, status=0, message=None):
        if status:
            raise ValueError(message or "Invalid task command.")
        raise _HelpRequested(message or getattr(self, "_help_message", None) or self.format_help())


class _HelpRequested(Exception):
    pass


def is_task_command(command: str) -> bool:
    return bool(_INVOCATION.match(command.lstrip(" \t\r\n")))


def _build_parser() -> _Parser:
    parser = _Parser(prog="harness")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    task = sub.add_parser("task", help="Manage background shell tasks")
    actions = task.add_subparsers(dest="task_action", required=True)
    ls = actions.add_parser("list", help="List background tasks")
    ls.add_argument("--status", choices=("running", "completed", "failed", "killed"))
    ls.add_argument("--limit", type=int, default=50)
    actions.add_parser("status", help="Show task status").add_argument("task_id")
    logs = actions.add_parser("logs", help="Read recent task logs")
    logs.add_argument("task_id")
    logs.add_argument("--tail", type=int, default=200)
    actions.add_parser("kill", help="Stop a running background task").add_argument("task_id")
    return parser


async def run_task_command(service, command: str, run: dict | None = None) -> dict:
    try:
        parts = shlex.split(command)
    except ValueError as error:
        return {"exit_code": 1, "stdout": "", "stderr": f"Invalid quoting in task command: {error}"}
    if parts[:2] != ["harness", "task"]:
        return {"exit_code": 1, "stdout": "", "stderr": "Use one standalone harness task command."}
    parser = _build_parser()
    try:
        args = parser.parse_args(parts[1:])
    except _HelpRequested as help_exc:
        return {"exit_code": 0, "stdout": str(help_exc), "stderr": ""}
    except ValueError as error:
        return {"exit_code": 1, "stdout": "", "stderr": str(error)}
    try:
        action = args.task_action
        if action == "list":
            result = service.list(status=args.status, limit=args.limit)
        elif action == "status":
            result = service.get(args.task_id)
        elif action == "logs":
            result = await service.logs(args.task_id, tail=args.tail)
        elif action == "kill":
            result = await service.kill(args.task_id)
        else:
            raise ValueError(f"Unknown task action: {action}")
        return {"exit_code": 0, "stdout": json.dumps(result, ensure_ascii=False), "stderr": ""}
    except (NotFound, ValueError) as error:
        return {"exit_code": 1, "stdout": "", "stderr": str(error)}
