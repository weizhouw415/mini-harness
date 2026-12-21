from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

from harness.scheduler.commands import add_commands as add_schedule_commands, fields_from_args
from harness.scheduler.triggers import ScheduleError


def main():
    parser = argparse.ArgumentParser(prog="mini-harness")
    parser.add_argument("--url", default=os.environ.get("HARNESS_URL", "http://127.0.0.1:8000"))
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    run = commands.add_parser("run")
    run.add_argument("task")
    run.add_argument("--session")
    run.add_argument("--worker", help="Pin the run to a specific Worker")
    run.add_argument("--approval-mode", choices=("auto", "manual", "allow"), default="auto",
                     help="Tool approval policy (default: auto)")
    run.add_argument("--wait", action="store_true")
    local = commands.add_parser("local", help="Start the local server and workers")
    local.add_argument("--headless", action="store_true", help="Start the browser Workers without desktop control")
    commands.add_parser("workers")
    add_schedule_commands(commands)
    browser = commands.add_parser("browser", help="Save a frame from a run's built-in browser")
    browser.add_argument("run_id")
    browser.add_argument("--output", type=Path, required=True, help="Destination JPEG file")
    memory = commands.add_parser("memory", help="Manage saved memories")
    memory.add_argument("--session", required=True, help="Session that owns the memory")
    memory_commands = memory.add_subparsers(dest="memory_command", required=True)
    memory_commands.add_parser("profile")
    search = memory_commands.add_parser("search")
    search.add_argument("query", nargs="?", default="")
    history = memory_commands.add_parser("history", help="Search retained run history")
    history_commands = history.add_subparsers(dest="history_command", required=True)
    history_commands.add_parser("recent")
    history_commands.add_parser("search").add_argument("query")
    history_get = history_commands.add_parser("get")
    history_get.add_argument("run_id")
    history_get.add_argument("query", nargs="?", default="")
    history_event = history_commands.add_parser("event")
    history_event.add_argument("run_id")
    history_event.add_argument("seq", type=int)
    history_event.add_argument("offset", nargs="?", type=int, default=0)
    history_field = history_commands.add_parser("field")
    history_field.add_argument("run_id")
    history_field.add_argument("field", choices=("task", "output"))
    history_field.add_argument("offset", nargs="?", type=int, default=0)
    for action in ("get", "source", "forget"):
        memory_commands.add_parser(action).add_argument("id")
    remember = memory_commands.add_parser("remember")
    remember.add_argument("--key", required=True)
    remember.add_argument("--value", required=True)
    remember.add_argument("--type", dest="kind", choices=("preference", "fact", "project", "episode", "short_term"), default="preference")
    remember.add_argument("--scope", choices=("session", "global"), default="session")
    remember.add_argument("--expected-version", type=int)
    for verb in ("status", "trace", "resume", "cancel"):
        commands.add_parser(verb).add_argument("run_id")
    commands.add_parser("compact", help="Summarize earlier context before the run's next model step").add_argument("run_id")
    approval = commands.add_parser("approve")
    approval.add_argument("run_id")
    approval.add_argument("call_id")
    approval.add_argument("decision", choices=["allow", "deny"])
    args = parser.parse_args()
    if args.command == "local":
        from harness.local import main as local_main

        raise SystemExit(local_main(headless=args.headless))

    if args.command == "serve":
        import uvicorn
        from harness.api.server import create_app

        local_ui = args.host in {"127.0.0.1", "::1", "localhost"}
        uvicorn.run(lambda: create_app(local_ui=local_ui), factory=True,
                    host=args.host, port=args.port, proxy_headers=not local_ui)
        return

    token = os.environ.get("HARNESS_API_TOKEN")
    if not token:
        parser.error("Set HARNESS_API_TOKEN.")
    with httpx.Client(timeout=180, base_url=args.url, headers={"Authorization": f"Bearer {token}"}) as client:
        def request(method: str, path: str, **kwargs):
            response = client.request(method, path, **kwargs)
            if response.is_error:
                print(response.text, file=sys.stderr)
                raise SystemExit(1)
            return response

        def send(method: str, path: str, **kwargs):
            return request(method, path, **kwargs).json()

        command = args.command
        try:
            if command == "run":
                result = send("POST", "/v1/runs", json={
                    "task": args.task, "worker_id": args.worker, "session_id": args.session,
                    "approval_mode": args.approval_mode, "route_by_tool": args.worker is None,
                })
                if args.wait:
                    while result["status"] in {"queued", "running"}:
                        time.sleep(0.5)
                        result = send("GET", f"/v1/runs/{result['id']}")
            elif command == "workers":
                result = send("GET", "/v1/workers")
            elif command == "schedule":
                action = args.schedule_action
                path = "/v1/schedules"
                if action == "create":
                    result = send("POST", path, json=fields_from_args(args))
                elif action == "list":
                    result = send("GET", path)
                else:
                    path += "/" + quote(args.schedule_id, safe="")
                    if action == "get":
                        result = send("GET", path)
                    elif action == "history":
                        result = send("GET", path + "/history", params={"limit": args.limit})
                    elif action == "update":
                        result = send("PATCH", path, json=fields_from_args(args))
                    elif action == "delete":
                        result = send("DELETE", path)
                    else:
                        result = send("POST", path + "/" + action)
            elif command == "browser":
                response = request("GET", f"/v1/runs/{quote(args.run_id, safe='')}/browser")
                if response.status_code == 204:
                    print("No browser frame is available for this run.", file=sys.stderr)
                    raise SystemExit(1)
                try:
                    args.output.write_bytes(response.content)
                except OSError as error:
                    print(f"Could not save the browser frame: {error}", file=sys.stderr)
                    raise SystemExit(1) from error
                result = {"path": str(args.output), "frame": response.headers.get("X-Browser-Frame")}
            elif command == "memory":
                action = args.memory_command
                params = {"session_id": args.session}
                if action == "profile":
                    result = send("GET", "/v1/memory/profile", params=params)
                elif action == "search":
                    result = send("GET", "/v1/memory", params={**params, "q": args.query})
                elif action == "history":
                    if args.history_command == "recent":
                        result = send("GET", "/v1/memory/history/recent", params=params)
                    elif args.history_command == "search":
                        result = send("GET", "/v1/memory/history/search", params={**params, "q": args.query})
                    else:
                        path = "/v1/memory/history/" + quote(args.run_id, safe="")
                        if args.history_command == "get":
                            params["q"] = args.query
                        elif args.history_command == "event":
                            path += "/events/" + str(args.seq)
                            params["offset"] = args.offset
                        else:
                            path += "/fields/" + args.field
                            params["offset"] = args.offset
                        result = send("GET", path, params=params)
                elif action == "remember":
                    result = send("POST", "/v1/memory", json={
                        **params, "key": args.key, "content": args.value, "kind": args.kind,
                        "scope": args.scope, "expected_version": args.expected_version,
                    })
                else:
                    path = "/v1/memory/" + quote(args.id, safe="")
                    if action == "source":
                        path += "/source"
                    result = send("DELETE" if action == "forget" else "GET", path, params=params)
            else:
                path = "/v1/runs/" + quote(args.run_id, safe="")
                if command == "status":
                    result = send("GET", path)
                elif command == "trace":
                    result = send("GET", path + "/events")
                elif command == "approve":
                    result = send("POST", path + "/approve", json={
                        "call_id": args.call_id, "approved": args.decision == "allow",
                    })
                else:
                    result = send("POST", path + "/" + command)
        except ScheduleError as error:
            print(str(error), file=sys.stderr)
            raise SystemExit(1) from error
        except httpx.RequestError as error:
            print(f"API request failed: {error}", file=sys.stderr)
            raise SystemExit(1) from error
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.command == "run" and args.wait and result["status"] in {"failed", "cancelled"}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
