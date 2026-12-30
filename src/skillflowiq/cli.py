"""Command line: init, serve, run, status, resume, approve, events, verify, lock, pins."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from importlib import resources
from pathlib import Path
from typing import Any

from .errors import SkillFlowError
from .registry import SkillRegistry
from .service import Service
from .store import Store


def _print(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str))


def init_home(home: Path) -> None:
    """Create a ready-to-run home with the bundled demo Skills, policy and sample data."""
    if home.exists() and any(home.iterdir()):
        raise SkillFlowError(f"{home} is not empty")
    source = resources.files("skillflowiq") / "template"
    with resources.as_file(source) as path:
        shutil.copytree(path, home, dirs_exist_ok=True)
    SkillRegistry([home / "skills"]).write_lock(home / "skills.lock.json")


async def _run(home: Path, run_id: str | None, skill: str, inputs: dict[str, Any]) -> dict[str, Any]:
    async with Service(home) as service:
        return await service.engine.execute(run_id or service.engine.create_run(skill, inputs))


def _approve(home: Path, run_id: str, reject: bool) -> None:
    """A person decides at a terminal. There is deliberately no flag to skip the question."""
    if not sys.stdin.isatty():
        raise SkillFlowError("approval needs an interactive terminal")
    store = Store(home / ".state")
    pending = store.pending_approvals(run_id)
    if not pending:
        print("Nothing is waiting for approval.")
    for item in pending:
        print(f"\nStep {item['step_id']} wants to run:\n  {item['summary']}\n")
        word = "reject" if reject else "approve"
        if input(f"Type '{word}' to {word} exactly this action: ").strip() == word:
            store.decide_approval(run_id, item["step_id"], item["args_hash"], not reject, "cli")
            print(f"Recorded. Continue with: skillflowiq resume --home {home} {run_id}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="skillflowiq")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def command(name: str, text: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=text)
        p.add_argument("--home", type=Path, default=Path("skillflowiq-home"))
        return p

    command("init", "create a home directory with demo Skills and data")
    command("serve", "run the MCP server over stdio").add_argument("--no-tasks", action="store_true", help="do not offer the Tasks extension")
    p = command("run", "execute a Skill")
    p.add_argument("skill")
    p.add_argument("--inputs", default="{}", help="JSON object")
    command("resume", "continue an interrupted or approved run").add_argument("run_id")
    command("status", "list runs, or show one").add_argument("run_id", nargs="?")
    command("events", "show a run's audit log").add_argument("run_id")
    command("verify", "re-verify a finished run in a separate process").add_argument("run_id")
    p = command("approve", "approve or reject a waiting step")
    p.add_argument("run_id")
    p.add_argument("--reject", action="store_true")
    command("lock", "approve the current content of all Skills")
    command("skills", "list usable and rejected Skills")
    command("pins", "print digests of downstream tool definitions, for `pin` in policy.yaml")
    a = parser.parse_args(argv)
    try:
        if a.cmd == "init":
            init_home(a.home)
            print(f"Created {a.home}")
        elif a.cmd == "serve":
            from .server import build_server
            build_server(Service(a.home), tasks=not a.no_tasks).run("stdio")
        elif a.cmd in ("run", "resume"):
            out = asyncio.run(_run(a.home, getattr(a, "run_id", None), getattr(a, "skill", ""), json.loads(getattr(a, "inputs", "{}"))))
            _print(out)
            return 0 if out["status"] == "completed" else 2
        elif a.cmd == "status":
            service = Service(a.home)
            _print(service.engine.summary(a.run_id) if a.run_id else service.store.runs())
        elif a.cmd == "events":
            for e in Store(a.home / ".state").events(a.run_id):
                print(f"{e['n']:>4}  {e['type']:<24} {e['step_id']:<14} {json.dumps(e['payload'], ensure_ascii=False)[:150]}")
        elif a.cmd == "verify":
            report = asyncio.run(Service(a.home).engine.verify(a.run_id))
            _print(report)
            return 0 if report["passed"] else 2
        elif a.cmd == "approve":
            _approve(a.home, a.run_id, a.reject)
        elif a.cmd == "lock":
            reg = SkillRegistry([a.home / "skills"])
            reg.write_lock(a.home / "skills.lock.json")
            _print({"locked": reg.report.loaded, "rejected": reg.report.rejected})
        elif a.cmd == "skills":
            reg = SkillRegistry([a.home / "skills"], a.home / "skills.lock.json")
            _print({"usable": reg.report.loaded, "rejected": reg.report.rejected})
        elif a.cmd == "pins":
            async def pins() -> dict[str, str]:
                async with Service(a.home) as service:
                    return service.gateway.pins()
            _print(asyncio.run(pins()))
    except (SkillFlowError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
