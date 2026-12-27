"""Short-lived references for controls shown in one run's latest UI observation."""

from dataclasses import dataclass, field
from difflib import unified_diff
from typing import Any
from uuid import uuid4

from workers.common.actions import text_field

STALE = "Control is stale or unavailable. Inspect state again before acting."
MAX_STATE_CHARS = 12_000
MAX_DELTAS = 6


def label(value: str) -> str:
    return " ".join(value.split())[:180]


@dataclass
class Controls:
    prefix: str
    serial: int = 0
    targets: dict[str, Any] = field(default_factory=dict)
    _refs: dict[Any, str] = field(default_factory=dict)
    _scope: Any = None
    _previous: list[str] | None = None
    _revision: str | None = None
    _deltas: int = 0

    def reset(self) -> None:
        """Discard the baseline and bindings, without recycling old reference numbers."""
        self.targets.clear()
        self._refs.clear()
        self._scope = self._previous = self._revision = None
        self._deltas = 0

    def consume(self, action: dict) -> Any:
        """Never allow a second input to silently reuse the previous action's target."""
        if action["action"] in {"screen_info", "apps", "observe", "screenshot"}:
            return None
        targets, self.targets = self.targets, {}
        if action["action"] in {"click_ref", "fill"}:
            ref = text_field(action, "ref", limit=10)
            if ref not in targets:
                raise ValueError(STALE)
            return targets[ref]
        return None

    def describe(self, rows, *, scope=None, full=False) -> dict:
        if scope != self._scope:
            self.reset()
            self._scope = scope
        targets, refs = {}, {}
        lines = []
        size = 0
        partial = False
        for text, target in rows:
            if size + len(text) + 40 > MAX_STATE_CHARS:
                lines.append("[more controls omitted]")
                partial = True
                break
            if text == "[partial accessibility tree]":
                partial = True
            if target is not None:
                key = getattr(target, "ref_key", target)
                ref = self._refs.get(key)
                if ref is None:
                    self.serial += 1
                    ref = f"{self.prefix}{self.serial}"
                refs[key] = ref
                targets[ref] = target
                indent = len(text) - len(text.lstrip())
                text = f"{text[:indent]}[{ref}] {text[indent:]}"
            size += len(text) + 1
            lines.append(text)
        revision = uuid4().hex[:16]
        result = {"state": "\n".join(lines), "state_id": revision,
                  "unchanged": self._previous == lines and not partial}
        if partial:
            result["state_partial"] = True
        elif not full and self._previous is not None and self._deltas < MAX_DELTAS:
            # Keep the full snapshot for trace replay and context checkpoint recovery.
            # Use standard line ranges and +/- lines without the two file headers.
            patch = list(unified_diff(self._previous, lines, n=0, lineterm=""))[2:]
            delta = "\n".join(patch)
            if not delta or len(delta) < len(result["state"]):
                result.update(state_base=self._revision, state_diff=delta)
        self._deltas = self._deltas + 1 if "state_base" in result else 0
        self._previous = None if partial else lines
        self._revision = revision
        self.targets, self._refs = targets, refs
        return result
