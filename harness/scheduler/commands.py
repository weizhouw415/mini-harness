"""The same schedule commands for the terminal and the agent's Bash interface."""

from __future__ import annotations

import argparse
import json
import re
import shlex

from harness.scheduler.triggers import ScheduleError
from harness.storage.sqlite import Conflict, NotFound

SCHEDULE_GUIDANCE = """Scheduled agent tasks are managed with standalone `harness schedule` commands.
Use `harness schedule --help` for syntax. Create a self-contained task that does not rely on this
conversation. Use the specified IANA time zone, or Asia/Shanghai when the user does not specify one.
Schedule commands require an explicit user request. They run without approval in auto or allow mode,
and mutations require approval in manual mode.
Report the schedule name, time zone, next execution, delivery channel and schedule ID after creating it.
Feishu-created schedules deliver results to the requesting user's Feishu chat by default. For Web
requests to send results to Feishu, use `--delivery feishu` and `--recipient OPEN_ID` when needed.
Scheduled runs
must not create or trigger other schedules. Do not set approval mode to allow."""

_INVOCATION = re.compile(r"\A(?:harness|'harness'|\"harness\")[ \t]+(?:schedule|'schedule'|\"schedule\")(?=$|[^\w./-])")
MUTATIONS = {"create", "update", "pause", "resume", "run", "delete"}


class Parser(argparse.ArgumentParser):
    def _print_message(self, message, file=None):
        # Internal help is returned as a tool result rather than printed by the server.
        self._help_message = message

    def error(self, message):
        raise ScheduleError(message)

    def exit(self, status=0, message=None):
        if status:
            raise ScheduleError(message or "Invalid schedule command.")
        raise HelpRequested(message or getattr(self, "_help_message", None) or self.format_help())


class HelpRequested(Exception):
    pass


def _fields(parser, *, create=False):
    parser.add_argument("--name", required=create)
    parser.add_argument("--task", required=create)
    timing = parser.add_mutually_exclusive_group(required=create)
    timing.add_argument("--cron")
    timing.add_argument("--every")
    timing.add_argument("--at")
    timing.add_argument("--in", dest="delay")
    parser.add_argument("--timezone")
    parser.add_argument("--worker", dest="worker_id")
    parser.add_argument("--approval-mode", choices=("auto", "manual", "allow"))
    parser.add_argument("--max-runs", type=int)
    parser.add_argument("--delivery", dest="delivery_channel", choices=("web", "feishu"))
    parser.add_argument("--recipient", dest="delivery_recipient", help="Feishu recipient Open ID")
    if create:
        parser.add_argument("--session", dest="session_id")
        parser.add_argument("--paused", action="store_true")
    else:
        parser.add_argument("--clear-worker", action="store_true")
        parser.add_argument("--clear-max-runs", action="store_true")


def add_commands(parent):
    parser = parent.add_parser("schedule", help="Manage scheduled agent tasks")
    actions = parser.add_subparsers(dest="schedule_action", required=True)
    _fields(actions.add_parser("create", help="Create a schedule"), create=True)
    actions.add_parser("list", help="List schedules")
    for name in ("get", "pause", "resume", "run", "delete"):
        actions.add_parser(name).add_argument("schedule_id")
    update = actions.add_parser("update")
    update.add_argument("schedule_id")
    _fields(update)
    history = actions.add_parser("history")
    history.add_argument("schedule_id")
    history.add_argument("--limit", type=int, default=50)
    return parser


def fields_from_args(args):
    result = {}
    for key in ("name", "task", "cron", "every", "at", "timezone", "worker_id", "approval_mode", "max_runs", "session_id",
                "delivery_channel", "delivery_recipient"):
        value = getattr(args, key, None)
        if value is not None:
            result[key] = value
    if getattr(args, "delay", None) is not None:
        result["in"] = args.delay
    if getattr(args, "paused", False):
        result["paused"] = True
    if getattr(args, "clear_worker", False):
        if "worker_id" in result:
            raise ScheduleError("Choose --worker or --clear-worker.")
        result["worker_id"] = None
    if getattr(args, "clear_max_runs", False):
        if "max_runs" in result:
            raise ScheduleError("Choose --max-runs or --clear-max-runs.")
        result["max_runs"] = None
    return result


def is_schedule_command(command):
    return bool(_INVOCATION.match(command.lstrip(" \t\r\n")))


def parse_command(command):
    try:
        parts = shlex.split(command)
    except ValueError as error:
        raise ScheduleError("Invalid quoting in schedule command.") from error
    if parts[:2] != ["harness", "schedule"]:
        raise ScheduleError("Use one standalone harness schedule command.")
    parser = Parser(prog="harness")
    add_commands(parser.add_subparsers(dest="command", required=True, parser_class=Parser))
    try:
        return parser.parse_args(parts[1:])
    except HelpRequested as error:
        return argparse.Namespace(schedule_action="help", help_text=str(error))


def execute(service, args, run=None, *, scheduled=False):
    action = args.schedule_action
    if action == "help":
        return {"help": args.help_text, "guidance": SCHEDULE_GUIDANCE, "commands": ["create", "list", "get", "update", "pause", "resume", "run", "history", "delete"],
                "example": "harness schedule create --name '日报' --cron '0 9 * * *' --timezone Asia/Shanghai --task '整理日报'"}
    if action == "create":
        return service.create(fields_from_args(args), run)
    if action == "list":
        return service.list(run)
    if action == "get":
        return service.get(args.schedule_id, run)
    if action == "history":
        return service.history(args.schedule_id, run, limit=args.limit)
    if action == "update":
        return service.update(args.schedule_id, fields_from_args(args), run)
    if action == "run":
        return service.trigger(args.schedule_id, manual=not scheduled, run=run)
    return service.change_status(args.schedule_id, action, run)


def run_schedule_command(service, args, run):
    try:
        result = execute(service, args, run)
        return {"exit_code": 0, "stdout": json.dumps(result, ensure_ascii=False), "stderr": ""}
    except (ScheduleError, Conflict, NotFound) as error:
        return {"exit_code": 1, "stdout": "", "stderr": str(error)}
