from __future__ import annotations

from base64 import b64decode, b64encode
from collections.abc import Callable
from hashlib import sha256
from pathlib import Path

from harness.artifacts.files import MAX_PREVIEWS, RASTER_MIME, workspace_path
from harness.storage.sqlite import NotFound, RunStore


def artifact_block(file: dict, kind: str) -> dict:
    return {
        "type": kind, "artifact_id": file["id"], "name": file["name"], "path": file["path"],
        "mime_type": file["mime_type"], "size": file["size"], "version": file["version"],
    }


def has_visual_result(result: dict) -> bool:
    content = result.get("content")
    return (isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "image" for block in content
    )) or bool(result.get("artifact") and result.get("mime_type") in RASTER_MIME)


def ui_history(assistants: list[dict], results: dict) -> dict[str, bool]:
    """Map required calls to whether their delta has a visible, earlier baseline."""
    snapshots = {}
    visible = {}
    for entry in assistants:
        for call in entry["calls"]:
            call_id = call["call_id"]
            data = results.get(call_id, {})
            result = data.get("result", {})
            if data.get("tool") not in {"computer_use", "browser_use"} or not result.get("state_id"):
                continue
            revision = result["state_id"]
            base = result.get("state_base") if "state_diff" in result else None
            snapshots[revision] = (call_id, base if base in snapshots else None)
            if entry is not assistants[-1]:
                continue
            while revision:
                key, revision = snapshots[revision]
                if key in visible:
                    break
                visible[key] = revision is not None
    return visible


def model_result(data: dict, *, latest: bool, use_diff: bool = False) -> dict:
    """Keep the complete trace on disk, without replaying duplicate GUI data or obsolete controls."""
    result = data["result"]
    if data.get("tool") not in {"computer_use", "browser_use"}:
        return result
    visible = dict(result)
    if visible.get("artifact"):
        visible.pop("artifact")
        for block in visible.pop("content", []):
            if block.get("type") == "image" and block.get("artifact_id"):
                visible["artifact_id"] = block["artifact_id"]
        visible["screenshot"] = True
    if "state" in visible:
        if latest and use_diff and "state_diff" in visible:
            visible.pop("state")
        else:
            visible.pop("state_diff", None)
            visible.pop("state_base", None)
            if not latest:
                visible.pop("state_id", None)
                visible["state"] = "[past UI snapshot omitted]"
    # The CLI's stdout is a JSON rendering of fields already present at the top level.
    if "ok" in visible or "state" in result or "screenshot" in visible or "apps" in visible:
        visible.pop("stdout", None)
    return visible


def persist_content(store: RunStore, run_id: str, blocks: list, *, preview_prefix: str = "previews") -> list[dict]:
    content = []
    for block in blocks[:32]:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text" and isinstance(block.get("text"), str):
            content.append({"type": "text", "text": block["text"][:8_200]})
        if kind not in ("image", "artifact"):
            continue
        try:
            data = block.get("data")
            if kind == "image" and data is None:
                encoded = block.get("data_base64")
                if isinstance(encoded, str) and len(encoded) <= 1_048_576:
                    data = b64decode(encoded, validate=True)
            if not isinstance(data, bytes):
                raise ValueError("Missing file data.")
            if kind == "image":
                name, mime_type = block.get("name"), block.get("mime_type")
                if (not isinstance(name, str) or "/" in name or len(data) > 768 * 1024
                        or mime_type not in RASTER_MIME):
                    raise ValueError("Invalid or oversized preview image.")
                directory = preview_prefix
                source_path = block.get("source_path")
                if source_path is not None:
                    source_path = workspace_path(source_path)
                    directory += "/" + sha256(source_path.encode()).hexdigest()[:16]
                file = store.add_run_file(run_id, "preview", f"{directory}/{name}", data, mime_type=mime_type)
            else:
                file = store.add_run_file(run_id, "output", block.get("path"), data)
        except ValueError:
            content.append({"type": "text", "text": "A returned file could not be registered."})
        else:
            stored = artifact_block(file, kind)
            if kind == "image" and source_path:
                stored["source_path"] = source_path
            content.append(stored)
    return content


class VisualContext:
    """Encode the current request's selected images for Chat Completions."""

    def __init__(self, file_path: Callable[[str], Path] | None):
        self.file_path = file_path
        self.count = 0
        self.bytes = 0
        self.seen: set[Path] = set()

    def image(self, block: dict, legacy_path: Path | None = None) -> dict | None:
        mime_type = block.get("mime_type")
        if self.count >= MAX_PREVIEWS or mime_type not in RASTER_MIME:
            return None
        try:
            path = legacy_path
            if self.file_path and block.get("artifact_id"):
                path = self.file_path(block["artifact_id"])
            if path is None or path in self.seen:
                return None
            size = path.stat().st_size
            if size > 12 * 1024 * 1024 or (self.count and self.bytes + size > 8 * 1024 * 1024):
                return None
            data = path.read_bytes()
        except (OSError, NotFound):
            return None
        self.count += 1
        self.bytes += len(data)
        self.seen.add(path)
        return {"type": "image_url", "image_url": {
            "url": f"data:{mime_type};base64,{b64encode(data).decode('ascii')}",
        }}
