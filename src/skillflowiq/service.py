"""Wires the components together for one SkillFlowIQ home directory.

home/
  policy.yaml        operator-owned tool policy
  skills/            Agent Skills
  skills.lock.json   approved file digests (Skills that do not match are refused)
  workspace/         the only directory tools may touch
  .state/            database, audit key and traces
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

from .errors import LeaseHeld
from .faults import FaultPlan
from .gateway import ToolGateway
from .registry import SkillRegistry
from .runtime import Engine, EngineConfig
from .security import Policy, PolicyEngine
from .store import Store
from .telemetry import Telemetry


class Service:
    def __init__(self, home: Path | str, *, state: Path | str | None = None, targets: dict[str, Any] | None = None,
                 faults: FaultPlan | None = None, config: EngineConfig | None = None,
                 require_lock: bool = True) -> None:
        self.home = Path(home).resolve()
        state_dir = Path(state).resolve() if state else self.home / ".state"
        workspace = self.home / "workspace"
        workspace.mkdir(exist_ok=True)
        self.store = Store(state_dir)
        self.telemetry = Telemetry(state_dir / "traces.jsonl")
        policy = Policy.load(self.home / "policy.yaml", {"WORKSPACE": str(workspace), "PYTHON": sys.executable})
        lock = self.home / "skills.lock.json"
        self.registry = SkillRegistry([self.home / "skills"], lock if require_lock else None)
        self.gateway = ToolGateway(PolicyEngine(policy), self.store, self.telemetry, targets, faults)
        self.engine = Engine(self.store, self.registry, self.gateway, self.telemetry, config)
        self._runs: dict[str, asyncio.Task[Any]] = {}
        self._users = 0
        for label, reason in self.registry.report.rejected.items():
            self.store.event("-", "security.skill_rejected", {"skill": label, "reason": reason})

    async def __aenter__(self) -> "Service":
        self._users += 1
        if self._users == 1:
            await self.gateway.__aenter__()
        return self

    async def __aexit__(self, *_: object) -> None:
        self._users -= 1
        if self._users:
            return
        for task in self._runs.values():
            task.cancel()
        await asyncio.gather(*self._runs.values(), return_exceptions=True)
        await self.gateway.__aexit__()
        self.telemetry.close()

    def launch(self, run_id: str) -> asyncio.Task[Any]:
        """Execute in the background. Safe to call repeatedly."""
        task = self._runs.get(run_id)
        if task is None or task.done():
            task = self._runs[run_id] = asyncio.create_task(self._guarded(run_id), name=run_id)
        return task

    async def _guarded(self, run_id: str) -> dict[str, Any]:
        try:
            return await self.engine.execute(run_id)
        except LeaseHeld:  # another live process is already on it
            return self.engine.summary(run_id)
        except Exception as exc:
            self.store.set_run(run_id, "failed", error={"code": "internal", "message": f"{type(exc).__name__}: {exc}"})
            return self.engine.summary(run_id)
