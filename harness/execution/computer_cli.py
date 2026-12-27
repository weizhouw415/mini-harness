"""Parse server-routed browser and computer commands without invoking a shell."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from harness.artifacts.files import workspace_path
from workers.common.actions import CHROME_ACTIONS, CHROME_SESSION_ACTIONS, SCROLL_DIRECTIONS, app_name

_SCREEN_COMMANDS = """\
  screenshot [--output PATH]                 Capture the screen and optionally save it in the workspace.
  observe                                   Capture the current view.
  state [--full]                            Inspect controls. --full requests a fresh full tree.
  click --ref REF                           Press a control from the latest state.
  fill --ref REF TEXT                       Replace a field's value without submitting it.
  screen-info                               Show the screen or viewport dimensions.
  click|double-click|right-click X Y          Click a coordinate.
  move X Y                                  Move the pointer.
  drag X Y END_X END_Y                       Drag between coordinates.
  type TEXT                                 Enter text.
  key KEY                                   Press a named key or shortcut, such as Control+L.
  scroll DIRECTION AMOUNT [--x X --y Y]       Scroll up, down, left, or right by pixels.
"""

_BROWSER_COMMANDS = """\
  click|double-click|right-click --selector CSS
  type TEXT [--selector CSS]                 Enter text.
  key KEY [--selector CSS]                   Press a named key or shortcut.
  navigate URL                              Navigate the browser to an HTTP or HTTPS URL.
  download X Y [--path PATH]                  Download by clicking a coordinate.
  download --selector CSS [--path PATH]      Download by clicking a browser element.
  upload --selector CSS PATH                 Upload a workspace file through a browser element.
"""

_GUI_OPTIONS = """Add --state for fresh controls after an action, or --observe for a screenshot.
Use state --observe for both. Refresh after input. state_diff updates state_base using +/- lines.
Only unchanged or re-observed references remain valid. If controls are missing, use the screenshot.
Verify the recipient and content before a separate send/submit action. Do not repeat an action if only
the observation failed. Screenshots arrive inline. Only --output writes a file in the target's workspace.
Screenshot output accepts PNG, JPEG, and WebP. Quote text, selectors, and URLs with shell
metacharacters. Submit each command separately. Use -- before a positional argument beginning with --.
"""

COMPUTER_HELP = f"""Usage: harness computer [--target browser|desktop] COMMAND [ARGS] [--state|--observe]

{_SCREEN_COMMANDS}{_BROWSER_COMMANDS}
macOS desktop only:
  apps                                      List running GUI apps and bundle identifiers.
  open-app NAME                             Activate an installed application by name or bundle ID.

Use harness browser for web pages. For runs that select an environment per tool, computer
controls the local desktop by default, with a separate workspace from Bash. Pinned runs default to their own environment.
{_GUI_OPTIONS}"""

BROWSER_HELP = f"""Usage: harness browser COMMAND [ARGS] [--state|--observe]

{_SCREEN_COMMANDS}{_BROWSER_COMMANDS}
Control the run's private Chromium page. It shares a workspace with Bash in runs that
select an environment per tool.
{_GUI_OPTIONS}"""

CHROME_HELP = """Usage: harness chrome COMMAND [ARGS] [--state|--observe]

Only when the user requests an existing Chrome tab, on a desktop with Playwright Extension:
  connect                   Ask the user to select tabs in Chrome within 90 seconds.
  tabs                      List the shared HTTP(S) tabs and their run-local IDs.
  use ID [--state]          Select one shared tab for this run, without changing desktop focus.
  state [--full]            Inspect the selected tab. --full requests a new full tree.
  click --ref c1 [--state]  Click a control from that tab's latest state.
  fill --ref c2 TEXT        Replace a field without submitting.
  disconnect                Release shared tabs. Leave Chrome and its tabs open.

Also supports screenshot, observe, screen-info, click|double-click|right-click X Y, move X Y,
drag X Y END_X END_Y, key KEY, type TEXT and scroll DIRECTION AMOUNT [--x X --y Y].
Add --state or --observe to an input command. Only the user may approve in Chrome.
Use a standalone command. For private browsing use harness browser.
"""

_INVOCATION = re.compile(r"\A[ \t]*harness[ \t]+(computer|browser|chrome)(?=$|[^\w./-])")
_POINT_KEYS = ("x", "y", "end_x", "end_y")
_CLICKS = {"click", "double-click", "right-click"}
_BROWSER_ONLY = {"navigate", "download", "upload"}
_OPTIONS = {
    "screenshot": {"output"},
    "click": {"selector", "ref"},
    "fill": {"ref"},
    "double-click": {"selector"},
    "right-click": {"selector"},
    "type": {"selector"},
    "key": {"selector"},
    "scroll": {"x", "y"},
    "download": {"selector", "path", "output"},
    "upload": {"selector", "path"},
}
_COMMANDS = {*_OPTIONS, "observe", "screen-info", "move", "drag", "navigate", "apps", "open-app", "state"}
_FLAGS = {"help", "observe", "state", "full"}
_VALUE_OPTIONS = {"target", "selector", "ref", "output", "path", "x", "y"}
_LITERAL_ERROR = "Use one literal GUI command without shell expansions, pipes, or redirects."


@dataclass(frozen=True)
class ComputerCommand:
    action: dict | None
    observe: bool = False
    output: str | None = None
    entrypoint: str = "computer"


def _literal_words(command: str) -> list[str]:
    words: list[str] = []
    word: list[str] = []
    quote = ""
    started = False
    index = 0
    while index < len(command):
        char = command[index]
        index += 1
        if ord(char) < 32 and char not in "\t\n" or char == "\x7f":
            raise ValueError("Computer commands cannot contain control characters.")
        if char == quote:
            quote = ""
        elif quote == "'":
            word.append(char)
        elif char == "\\":
            if index == len(command) or command[index] in "\n\r":
                raise ValueError(_LITERAL_ERROR)
            if not quote or command[index] in '\\"$`':
                escaped = command[index]
                if (ord(escaped) < 32 and escaped != "\t") or escaped == "\x7f":
                    raise ValueError("Computer commands cannot contain control characters.")
                word.append(escaped)
                index += 1
            else:
                word.append(char)
            started = True
        elif char in "$`" or (not quote and (char in ";|&<>()\n*?[]{}" or (not started and char in "#~"))):
            raise ValueError(_LITERAL_ERROR)
        elif quote:
            word.append(char)
        elif char in "'\"":
            quote = char
            started = True
        elif char in " \t":
            if started:
                words.append("".join(word))
                word.clear()
                started = False
        else:
            word.append(char)
            started = True
    if quote:
        raise ValueError("Close quoted text in the harness computer command.")
    if started:
        words.append("".join(word))
    return words


def _arguments(words: list[str]) -> tuple[list[str], dict[str, str | bool]]:
    values: list[str] = []
    options: dict[str, str | bool] = {}
    tokens = iter(words)
    for token in tokens:
        if token == "--":
            values.extend(tokens)
            break
        if not token.startswith("--"):
            values.append(token)
            continue
        name, equals, value = token[2:].partition("=")
        if name in options:
            raise ValueError(f"Duplicate computer option --{name}.")
        if name in _FLAGS and not equals:
            options[name] = True
        elif name in _VALUE_OPTIONS:
            value = value if equals else next(tokens, "")
            if not value or (not equals and value.startswith("--")):
                raise ValueError(f"Computer option --{name} requires a value.")
            options[name] = value
        else:
            raise ValueError(f"Unknown computer option: {token}.")
    return values, options


def _path(value: str) -> str:
    path = workspace_path(value.removeprefix("./"))
    root = path.split("/", 1)[0].lower()
    if root == ".mini-harness" or root.startswith(".mini-harness-cli-"):
        raise ValueError("Choose a user file in the run workspace.")
    return path


def _number(value: str, name: str, minimum: int = 0) -> int:
    if not re.fullmatch(r"\+?[0-9]{1,6}", value) or not minimum <= int(value) <= 100_000:
        raise ValueError(f"{name} must be an integer from {minimum} to 100000.")
    return int(value)


def _expect(command: str, args: list[str], count: int, syntax: str = "") -> None:
    if len(args) != count:
        raise ValueError(f"Usage: harness computer {command}{' ' + syntax if syntax else ''}.")


def _url(value: str) -> str:
    try:
        url = urlsplit(value)
        if (len(value) <= 8192 and not any(char.isspace() for char in value)
                and url.scheme in {"http", "https"} and url.hostname and not url.username and not url.password):
            return value
    except ValueError:
        pass
    raise ValueError("Navigate requires an HTTP or HTTPS URL without embedded credentials.")


def parse_computer_command(command: str) -> ComputerCommand | None:
    """Return a typed GUI request only for a literal standalone invocation."""
    command = command.strip(" \t\r\n")
    invocation = _INVOCATION.match(command)
    if not invocation:
        return None
    entrypoint = invocation[1]
    if len(command.encode("utf-8")) > 128 * 1024:
        raise ValueError("Computer command is too long.")
    words = _literal_words(command)
    if words[:2] != ["harness", entrypoint]:
        raise ValueError(_LITERAL_ERROR)
    values, options = _arguments(words[2:])
    if options.pop("help", False) or not values or values == ["help"]:
        return ComputerCommand(action=None, entrypoint=entrypoint)
    name, *args = values
    chrome = entrypoint == "chrome"
    if name not in _COMMANDS and not (chrome and name in CHROME_SESSION_ACTIONS):
        raise ValueError(f"Unknown {entrypoint} command: {name}. Run harness {entrypoint} --help.")
    target = options.pop("target", None)
    if chrome:
        if (target is not None or {"selector", "path", "output"} & options.keys()
                or "chrome_" + name.replace("-", "_") not in CHROME_ACTIONS):
            raise ValueError("Use harness chrome --help for supported shared tab commands.")
        target = "desktop"
    if target is not None and target not in {"browser", "desktop"}:
        raise ValueError("Computer target must be browser or desktop.")
    if entrypoint == "browser":
        if target == "desktop":
            raise ValueError("Harness browser operates the private browser. Use harness computer for the desktop.")
        target = "browser"
    observe = bool(options.pop("observe", False))
    return_state = options.pop("state", False)
    full = options.pop("full", False)
    if full and name != "state":
        raise ValueError("Use --full only with state.")
    if name in {"connect", "tabs", "disconnect"} and (return_state or observe):
        raise ValueError("Select a shared tab with harness chrome use ID --state first.")
    if return_state and (observe or name in {"screenshot", "observe", "state", "screen-info", "apps"}):
        raise ValueError("Use --state alone after an action, or state --observe for both views.")
    extra = options.keys() - _OPTIONS.get(name, set())
    if extra:
        raise ValueError(f"Computer command {name} does not accept --{sorted(extra)[0]}.")

    action: dict = {"action": name.replace("-", "_")}
    if full:
        action["full"] = True
    if return_state:
        action["return_state"] = True
    if name in {"apps", "open-app"}:
        if target == "browser":
            raise ValueError("App commands require a macOS desktop.")
        target = "desktop"
    selector = options.get("selector")
    ref = options.get("ref")
    if ref is not None:
        if selector is not None or not re.fullmatch(("c" if chrome else "[mb]") + r"[1-9][0-9]{0,8}", ref):
            raise ValueError("Use a single control reference from the latest state, without a selector.")
        action["ref"] = ref
    if name in _BROWSER_ONLY or selector is not None:
        if target == "desktop":
            raise ValueError("Navigation, selectors, and file transfers require the browser target.")
        target = "browser"
    if target is not None:
        action["target"] = target
    if selector is not None:
        if not selector.strip() or len(selector) > 8192:
            raise ValueError("Selector must be a nonempty string of at most 8192 characters.")
        action["selector"] = selector

    output = None
    if name == "use":
        _expect(name, args, 1, "ID")
        action["tab"] = _number(args[0], "tab", minimum=1)
    elif name in {"screenshot", "observe", "screen-info", "state", "apps", "connect", "tabs", "disconnect"}:
        _expect(name, args, 0)
        if name in {"screenshot", "observe"} and observe:
            raise ValueError("This computer command already captures the screen.")
        if "output" in options:
            output = _path(options["output"])
            if PurePosixPath(output).suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                raise ValueError("Screenshot output must end in .png, .jpg, .jpeg, or .webp.")
    elif name == "open-app":
        _expect(name, args, 1, "NAME")
        action["app"] = app_name({"app": args[0]})
    elif name == "click" and ref is not None:
        _expect(name, args, 0, "--ref REF")
        action["action"] = "click_ref"
    elif name == "fill":
        _expect(name, args, 1, "--ref REF TEXT")
        if not ref or len(args[0]) > 4096:
            raise ValueError("Fill requires --ref REF and at most 4096 characters of text.")
        action["text"] = args[0]
    elif name in _CLICKS | {"move", "drag", "download"}:
        if selector is not None:
            _expect(name, args, 0, "--selector CSS")
        else:
            count = 4 if name == "drag" else 2
            _expect(name, args, count, "X Y END_X END_Y" if count == 4 else "X Y")
            action.update({key: _number(value, key) for key, value in zip(_POINT_KEYS, args)})
        if name == "download":
            if "path" in options and "output" in options:
                raise ValueError("Choose one option for the download path.")
            destination = options.get("path") or options.get("output")
            if destination:
                action["path"] = _path(destination)
    elif name in {"type", "key"}:
        _expect(name, args, 1, "TEXT" if name == "type" else "KEY")
        value = args[0]
        if (name == "type" and len(value) > 100_000) or (name == "key" and (not value.strip() or len(value) > 80)):
            raise ValueError(f"Invalid computer {name} argument.")
        action["text" if name == "type" else "key"] = value
    elif name == "scroll":
        _expect(name, args, 2, "DIRECTION AMOUNT")
        direction, amount = args
        if direction not in SCROLL_DIRECTIONS:
            raise ValueError("Scroll direction must be up, down, left, or right.")
        action.update(direction=direction, amount=_number(amount, "amount", minimum=1))
        if "x" in options or "y" in options:
            if "x" not in options or "y" not in options:
                raise ValueError("Scroll requires both --x and --y to move the pointer.")
            action.update(x=_number(options["x"], "x"), y=_number(options["y"], "y"))
    elif name == "navigate":
        _expect(name, args, 1, "URL")
        action["url"] = _url(args[0])
    elif name == "upload":
        if selector is None:
            raise ValueError("Upload requires --selector CSS.")
        _expect(name, args, 0 if "path" in options else 1, "--selector CSS PATH")
        action["path"] = _path(options["path"] if "path" in options else args[0])
    if chrome:
        action["action"] = "chrome_" + action["action"]
    return ComputerCommand(action=action, observe=observe, output=output, entrypoint=entrypoint)
