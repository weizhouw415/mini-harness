"""macOS application discovery and accessibility for a foreground desktop run."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from workers.common.actions import app_name, text_field
from workers.common.ui_state import STALE, Controls, label

_EDITABLE = {"AXTextField", "AXTextArea", "AXComboBox", "AXSearchField"}
_ATTRIBUTES = ["AXRole", "AXSubrole", "AXTitle", "AXDescription", "AXEnabled", "AXFocused", "AXSelected"]


def _apps(workspace) -> list:
    return [app for app in workspace.runningApplications() if app.activationPolicy() == 0 and app.localizedName()]


def _app_info(app) -> dict:
    return {"app": str(app.localizedName()), "bundle_id": str(app.bundleIdentifier() or "")}


def refresh_workspace() -> None:
    """Let AppKit deliver foreground changes on the worker's main thread."""
    from Foundation import NSDate, NSRunLoop

    NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.005))


def _get(ax, element, attribute):
    error, value = ax.AXUIElementCopyAttributeValue(element, attribute, None)
    return None if error else value


def _ax_app(ax, running):
    app = ax.AXUIElementCreateApplication(running.processIdentifier())
    ax.AXUIElementSetMessagingTimeout(app, 0.5)
    return app


def _activate(running, ax) -> bool:
    if ax is not None:
        app = _ax_app(ax, running)
        if _get(ax, app, "AXFrontmost") == 1:
            return True
        # A background worker's activateWithOptions: request can be accepted
        # without moving focus. Address only the exact running process.
        if ax.AXUIElementSetAttributeValue(app, "AXFrontmost", True) == 0:
            return True
    return running.activateWithOptions_(0)


def _identity(front) -> str:
    if front is None:
        return "unknown"
    return label(str(front.bundleIdentifier() or front.localizedName() or "unknown"))


def application(action: dict) -> dict:
    from AppKit import NSWorkspace

    workspace = NSWorkspace.sharedWorkspace()
    apps = _apps(workspace)
    if action["action"] == "apps":
        return {"apps": [_app_info(app) for app in apps[:100]]}
    name = app_name(action)
    matches = [app for app in apps if name.casefold() in {
        value.casefold() for value in _app_info(app).values()
    }]
    if len(matches) > 1:
        raise ValueError("Multiple running apps match. Use a unique application bundle identifier.")
    try:
        import ApplicationServices as ax
    except ImportError:
        ax = None
    if ax is not None and not ax.AXIsProcessTrusted():
        ax = None
    if matches:
        running = matches[0]
        launched = _activate(running, ax)

        def is_requested(front):
            return front.processIdentifier() == running.processIdentifier()
    else:
        url = workspace.URLForApplicationWithBundleIdentifier_(name)
        path = url.path() if url else workspace.fullPathForApplication_(name)
        if not path or not path.lower().endswith(".app"):
            raise ValueError("Could not resolve an installed application. Use apps to check running names.")
        launched = workspace.launchApplication_(path)

        def is_requested(front):
            return front.bundleURL() is not None and front.bundleURL().path() == path

    if not launched:
        raise RuntimeError("macOS could not activate that application. Check the foreground app before retrying.")
    # A launch request can return while the previous app still has keyboard focus.
    deadline = time.monotonic() + 3
    while True:
        front = workspace.frontmostApplication()
        if (front is not None and is_requested(front)
                and (ax is None or _get(ax, _ax_app(ax, front), "AXFrontmost") == 1)):
            return {"ok": True, "requested_app": name, **_app_info(front)}
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Launch requested for {name} but focus was not confirmed. "
                               f"macOS reports {_identity(front)} in front. Inspect before any input.")
        time.sleep(0.1)


def _string(value) -> str:
    return str(value) if isinstance(value, str) else ""


@dataclass(frozen=True)
class _Target:
    window: Any
    element: Any
    identity: tuple
    editable: bool
    pressable: bool

    @property
    def ref_key(self):
        # Values can change in place. Still check the full identity before acting.
        return self.element, self.identity[:2]


def _describe(ax, window, element):
    error, values = ax.AXUIElementCopyMultipleAttributeValues(element, _ATTRIBUTES, 0, None)
    if error:
        return "", None
    role, subrole, title, description, enabled, focused, selected = values
    role = _string(role)
    if _string(subrole) == "AXSecureTextField":
        return "AXSecureTextField [protected]", None
    if not role:
        return "", None
    editable = role in _EDITABLE
    name = _string(title) or _string(description)
    if not name and editable:
        name = _string(_get(ax, element, "AXPlaceholderValue"))
    value = ""
    if role in {"AXCheckBox", "AXRadioButton", "AXSwitch"}:
        checked = _get(ax, element, "AXValue")
        value = {0: "unchecked", 1: "checked", 2: "mixed"}.get(checked, "")
    elif role == "AXStaticText" or editable:
        value = _string(_get(ax, element, "AXValue"))
    if not name and not value and role in {"AXGroup", "AXSplitGroup", "AXScrollArea", "AXStaticText"}:
        return "", None
    flags = []
    target = None
    if enabled is False or enabled == 0:
        flags.append("disabled")
    elif role not in {"AXStaticText", "AXWindow", "AXSheet", "AXWebArea"}:
        error, actions = ax.AXUIElementCopyActionNames(element, None)
        pressable = not error and "AXPress" in actions
        if editable or pressable:
            target = _Target(window, element, (role, name, value), editable, pressable)
            if pressable:
                flags.append("click")
            if editable:
                flags.append("fill")
    if focused == 1:
        flags.append("focused")
    if selected == 1:
        flags.append("selected")
    text = " ".join(dict.fromkeys(filter(None, (role, label(name), label(value), *flags))))
    return text, target


def _rows(ax, window, focused):
    # Keep parent/child order stable as focus moves, including modal sheets.
    deadline = time.monotonic() + 1.5
    seen = set()
    pending = [(window, 0)]
    partial = False
    while pending:
        if len(seen) >= 800 or time.monotonic() > deadline:
            partial = True
            break
        element, depth = pending.pop()
        if element in seen:
            continue
        seen.add(element)
        text, target = _describe(ax, window, element)
        if text:
            yield "  " * min(depth, 32) + text, target
            depth += 1
        if text.startswith(("AXStaticText", "AXSecureTextField")):
            continue
        error, children = ax.AXUIElementCopyAttributeValues(element, "AXChildren", 0, 801, None)
        if not error and children:
            pending.extend((child, depth) for child in reversed(children))
        if element == window:
            pending.extend((child, depth) for child in reversed(_get(ax, window, "AXSheets") or []))
    if focused is not None and focused not in seen:
        text, target = _describe(ax, window, focused)
        if text:
            yield text, target
    if partial:
        yield "[partial accessibility tree]", None


def accessibility(controls: Controls, action: dict, target: _Target | None) -> dict:
    try:
        import ApplicationServices as ax
    except ImportError as exc:
        raise RuntimeError("Install Mini Harness with [desktop] for macOS accessibility support.") from exc
    from AppKit import NSWorkspace

    if not ax.AXIsProcessTrusted():
        raise PermissionError("Enable Accessibility for the desktop worker's launching app in macOS System Settings.")
    front = NSWorkspace.sharedWorkspace().frontmostApplication()
    if front is None:
        raise ValueError("No foreground app. Inspect the desktop screenshot.")
    if action.get("expected_bundle_id") and action["expected_bundle_id"] != front.bundleIdentifier():
        raise ValueError(f"Focus changed to {_identity(front)} after activation. Inspect before any input.")
    app = _ax_app(ax, front)
    if _get(ax, app, "AXFrontmost") != 1:
        raise ValueError(f"Cannot verify {_identity(front)} is still in front. Inspect state again before input.")
    window = _get(ax, app, "AXFocusedWindow")
    if window is None:
        raise ValueError(f"No accessible foreground window for {_identity(front)}. Inspect the desktop screenshot.")
    if action["action"] == "state":
        focused = _get(ax, app, "AXFocusedUIElement")
        return {**_app_info(front), "window": label(_string(_get(ax, window, "AXTitle"))),
                **controls.describe(_rows(ax, window, focused), scope=(front.processIdentifier(), window),
                                    full=action.get("full", False))}
    if target is None or target.window != window:
        raise ValueError(STALE)
    _, current = _describe(ax, window, target.element)
    if (current != target or _get(ax, target.element, "AXWindow") != window
            or _get(ax, app, "AXFrontmost") != 1):
        raise ValueError(STALE)
    if action["action"] == "fill":
        if not target.editable:
            raise ValueError("Choose a field marked fill in the latest state")
        value = text_field(action, "text", allow_empty=True, limit=4096)
        error = ax.AXUIElementSetAttributeValue(target.element, "AXValue", value)
    else:
        if not target.pressable:
            raise ValueError("Choose a control marked click in the latest state")
        error = ax.AXUIElementPerformAction(target.element, "AXPress")
    if error:
        raise RuntimeError(f"macOS accessibility error {error}. Inspect the UI before retrying.")
    role, name, _ = target.identity
    result = {"ok": True, "control": f"{role} {label(name)}".rstrip()}
    if action["action"] == "fill":
        result["value_matches"] = _get(ax, target.element, "AXValue") == value
    return result


def type_text(text: str, check) -> None:
    """Post Unicode directly, without changing the user's clipboard or splitting a surrogate pair."""
    import Quartz

    # Quartz takes a count of UTF-16 code units. Keep each event within 20 units.
    for start in range(0, len(text), 10):
        check()
        part = text[start:start + 10]
        length = len(part.encode("utf-16-le")) // 2
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventSetFlags(event, 0)
            Quartz.CGEventKeyboardSetUnicodeString(event, length, part)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
        time.sleep(0.01)
