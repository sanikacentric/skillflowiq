"""Shared fixtures-as-functions for the test suite."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from skillflowiq.cli import init_home
from skillflowiq.faults import Fault, FaultPlan
from skillflowiq.runtime import EngineConfig
from skillflowiq.service import Service
from skillflowiq.workbench import build_server

CSV = {"path": "data/sales.csv", "value": "amount", "group": "region", "report": "reports/s.md", "channel": "finance"}
REPO = {"path": "sample_repo", "report": "reports/r.md", "channel": "review"}
WB = "workbench/"


def new_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    init_home(home)
    return home


def service(home: Path, *faults: Fault, in_process: bool = True, **config: Any) -> Service:
    """In-process MCP server and verifier by default, for speed. Both still use the real SDK client."""
    config.setdefault("verify", "inproc")
    config.setdefault("backoff_s", 0.001)
    config.setdefault("poll_s", 0.01)
    ws = home / "workspace"
    targets = {"workbench": build_server(ws, ws / "outbox.db")} if in_process else None
    return Service(home, targets=targets, faults=FaultPlan(list(faults)), config=EngineConfig(**config))


def outbox(home: Path) -> list[tuple[str, str]]:
    path = home / "workspace" / "outbox.db"
    if not path.exists():
        return []
    with sqlite3.connect(path) as db:
        try:
            return db.execute("SELECT channel, reference FROM records").fetchall()
        except sqlite3.OperationalError:
            return []


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text, f"{old!r} not in {path}"
    path.write_text(text.replace(old, new))


def approve_all(svc: Service, run_id: str) -> None:
    for a in svc.store.pending_approvals(run_id):
        svc.store.decide_approval(run_id, a["step_id"], a["args_hash"], True, "test")
