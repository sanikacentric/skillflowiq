"""Fault injection for tests, benchmarks and demos. Inactive unless a plan is passed explicitly."""

from __future__ import annotations

import copy
import os
import signal
from dataclasses import dataclass, field
from typing import Any

from .errors import ToolError, ToolTimeout, TransientToolError


class SimulatedCrash(BaseException):
    """In-process stand-in for a crash. BaseException, so no handler can swallow it."""


@dataclass
class Fault:
    """`kind` happens on calls number `first`..`first+count-1` to `tool` ("*" matches any).

    kinds: transient, error, timeout_before, timeout_after, corrupt, drop_field, and
    crash at a named point: before_intent, after_intent, after_effect, after_record, in_verify.
    """

    tool: str
    kind: str
    first: int = 1
    count: int = 1
    field: str = ""
    delta: float = 1.0
    seen: int = 0

    def due(self, tool: str, kinds: set[str]) -> bool:
        if self.kind not in kinds or self.tool not in ("*", tool):
            return False
        self.seen += 1
        return self.first <= self.seen < self.first + self.count


CRASH_POINTS = {"before_intent", "after_intent", "after_effect", "after_record", "in_verify"}


@dataclass
class FaultPlan:
    faults: list[Fault] = field(default_factory=list)
    real_kill: bool = False
    fired: list[str] = field(default_factory=list)

    def before_call(self, tool: str) -> None:
        for f in self.faults:
            if f.due(tool, {"transient", "error", "timeout_before"}):
                self.fired.append(f"{f.kind}:{tool}")
                raise {"transient": TransientToolError, "error": ToolError, "timeout_before": ToolTimeout}[f.kind](
                    f"injected {f.kind}")

    def after_call(self, tool: str, output: dict[str, Any]) -> dict[str, Any]:
        for f in self.faults:
            if f.due(tool, {"timeout_after", "corrupt", "drop_field"}):
                self.fired.append(f"{f.kind}:{tool}")
                if f.kind == "timeout_after":
                    raise ToolTimeout("injected timeout after the tool had already run")
                output = copy.deepcopy(output)
                *parents, leaf = f.field.split(".")
                node = output
                for p in parents:
                    node = node[p]
                if f.kind == "drop_field":
                    node.pop(leaf, None)
                else:
                    node[leaf] = node[leaf] + f.delta if isinstance(node[leaf], (int, float)) else "corrupted"
        return output

    def point(self, name: str, tool: str) -> None:
        for f in self.faults:
            if f.due(tool, {name}):
                self.fired.append(f"{name}:{tool}")
                if self.real_kill:
                    os.kill(os.getpid(), signal.SIGKILL)
                raise SimulatedCrash(name)
