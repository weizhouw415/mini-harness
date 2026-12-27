"""Describe tool-facing execution state without exposing internal routing labels."""


def execution_context(workers: list[dict], run: dict, bound: dict, *, computer_use: bool) -> dict:
    def describe(target: str) -> dict:
        matches = []
        for row in workers:
            caps = row.get("capabilities") or {}
            environment = caps.get("environment")
            if target == "bash":
                matches_target = environment == "cloud-browser" and caps.get("bash") is True
            else:
                matches_target = environment in {"macos-desktop", "windows-desktop"} and caps.get("computer") is True
            if row.get("connected") and matches_target:
                matches.append(row)
        selected = bound.get("browser" if target == "bash" else "desktop")
        if selected:
            matches = [row for row in matches if row.get("worker_id") == selected.worker_id]
        systems = {row["capabilities"].get("operating_system", "unknown") for row in matches}
        systems = {value if value in {"macOS", "Windows", "Linux"} else "unknown" for value in systems}
        state = "not connected" if not matches else (
            "connected" if any(not row.get("run_id") or row.get("run_id") == run.get("id") for row in matches)
            else "busy")
        description = {"status": state, "operating_system": next(iter(systems)) if len(systems) == 1 else "unknown"}
        if computer_use and matches:
            for action in ("state", "open_app", "chrome_connect"):
                if all(action in (row["capabilities"].get("actions") or []) for row in matches):
                    description[action + "_supported"] = True
        return description

    result = {"bash_and_browser": describe("bash")}
    result["bash_and_browser"]["note"] = (
        "Bash and the browser share a workspace. Bash HOME is the workspace; "
        "the operating system describes the execution host, not necessarily the shell environment."
    )
    if computer_use:
        result["desktop"] = describe("desktop")
        result["desktop"]["note"] = "Desktop actions use a separate workspace; connection does not guarantee desktop permissions."
    return result
