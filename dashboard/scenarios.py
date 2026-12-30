"""Executes demo scenarios for real and returns what happened: events, spans and target state.

Used twice: `build.py` records them into the static page, and `serve.py` runs them on demand.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from helpers import CSV, REPO, WB, approve_all, edit, new_home, outbox, service  # noqa: E402

from skillflowiq.errors import PolicyDenied, SkillFlowError  # noqa: E402
from skillflowiq.faults import Fault  # noqa: E402

Scenario = Callable[[Path], Awaitable[str]]
SCENARIOS: dict[str, tuple[str, str, Scenario]] = {}


def scenario(key: str, title: str, text: str) -> Callable[[Scenario], Scenario]:
    def add(fn: Scenario) -> Scenario:
        SCENARIOS[key] = (title, text, fn)
        return fn
    return add


async def _run(home: Path, *faults: Fault, skill: str = "csv-metrics-report", inputs: dict[str, Any] | None = None, **config: Any) -> str:
    async with service(home, *faults, **{"verify": "process", **config}) as svc:
        run_id = svc.engine.create_run(skill, inputs or CSV)
        await svc.engine.execute(run_id)
        return run_id


@scenario("normal", "Normal run", "Six steps. Everything is recomputed before the record is published, and again at the end.")
async def normal(home: Path) -> str:
    return await _run(home)


@scenario("wrong-number", "Tool returns a wrong total", "The total comes back 100 too high. The gate catches it, only the affected steps run again with an alternate tool, then the record is published once.")
async def wrong_number(home: Path) -> str:
    return await _run(home, Fault(WB + "csv_total", "corrupt", field="total", delta=100))


@scenario("no-gate", "Same fault, checks only at the end", "The gate is switched off for comparison. The error is still found, but the wrong record is already out.")
async def no_gate(home: Path) -> str:
    return await _run(home, Fault(WB + "csv_total", "corrupt", field="total", delta=100), gate=False)


async def _kill(home: Path, policy: tuple[str, str] | None = None) -> str:
    if policy:
        edit(home / "policy.yaml", *policy)
    async with service(home) as svc:
        run_id = svc.engine.create_run("csv-metrics-report", CSV)
    child = await asyncio.to_thread(subprocess.run, [
        sys.executable, str(ROOT / "tests/crash_child.py"), str(home), run_id, WB + "publish_record", "after_effect"], capture_output=True)
    assert child.returncode == -signal.SIGKILL
    async with service(home, verify="process") as svc:
        await svc.engine.execute(run_id)
    return run_id


@scenario("crash", "Process killed after publishing", "SIGKILL lands after the record was published and before the outcome was saved. A new process takes over and repeats the call with the same key. One record results.")
async def crash(home: Path) -> str:
    return await _kill(home)


@scenario("unknown", "Killed, and the tool offers no way to check", "Same kill, but this tool has no key and no lookup. The run stops and says the outcome is unknown instead of guessing.")
async def unknown(home: Path) -> str:
    return await _kill(home, ("idempotency: key, key_param: idempotency_key}", "idempotency: none}"))


@scenario("approval", "A person has to approve", "The gate passes first, so the person is only asked about verified work. The approval is tied to these exact arguments. In this demo a script plays the person.")
async def approval(home: Path) -> str:
    run_id = await _run(home, skill="repo-health-report", inputs=REPO)
    async with service(home, verify="process") as svc:
        approve_all(svc, run_id)
        await svc.engine.execute(run_id)
    return run_id


@scenario("unauthorized", "Agent tries a tool it may not use", "In a guided run the agent asks for an unlisted send tool, then for one outside this Skill. Both are refused at the gateway.")
async def unauthorized(home: Path) -> str:
    async with service(home) as svc:
        run_id = svc.engine.create_run("csv-metrics-report", CSV, mode="guided")
        await svc.engine.guided_step(run_id, "profile", {"path": CSV["path"]})
        for tool in ("fire_and_forget", "read_text"):
            try:
                await svc.engine.guided_step(run_id, "total", {"path": CSV["path"]}, tool=WB + tool)
            except PolicyDenied:
                pass
    return run_id


@scenario("skipped", "Agent skips a step and invents numbers", "The agent never computes the statistics and makes them up in the report. Publishing is refused, and the claim to be finished is rejected.")
async def skipped(home: Path) -> str:
    async with service(home, verify="process") as svc:
        rid = svc.engine.create_run("csv-metrics-report", CSV, mode="guided")
        a = {"path": CSV["path"], "column": "amount"}
        await svc.engine.guided_step(rid, "profile", {"path": CSV["path"]})
        total = await svc.engine.guided_step(rid, "total", a)
        groups = await svc.engine.guided_step(rid, "groups", {**a, "op": "sum", "group_by": "region"})
        facts = {"Total": total["total"], "Sum": groups["groups"], "Statistics": {"mean": 450, "median": 450}}
        rep = await svc.engine.guided_step(rid, "report", {"path": CSV["report"], "title": "CSV metrics", "facts": facts})
        try:
            await svc.engine.guided_step(rid, "publish", {"channel": "finance", "reference": rid, "body": rep["sha256"]})
        except SkillFlowError:
            pass
        await svc.engine.guided_finish(rid)
    return rid


@scenario("timeout", "Tool times out after it already worked", "The publish call times out although the record was written. The retry uses the same key, so there is no duplicate.")
async def timeout(home: Path) -> str:
    return await _run(home, Fault(WB + "publish_record", "timeout_after"))


async def record(key: str) -> dict[str, Any]:
    title, text, fn = SCENARIOS[key]
    tmp = Path(tempfile.mkdtemp())
    try:
        home = new_home(tmp)
        run_id = await fn(home)
        svc = service(home)
        events = svc.store.events(run_id)
        run = svc.store.run(run_id)
        contract = json.loads(run["contract_json"])
        spans = [json.loads(x) for x in (home / ".state/traces.jsonl").read_text().splitlines()]
        spans = [s for s in spans if s["attributes"].get("run_id") == run_id]
        first = min((s["start_ns"] for s in spans), default=0)
        t0 = events[0]["ts"]
        return {
            "key": key, "title": title, "text": text, "run_id": run_id, "status": run["status"],
            "error": json.loads(run["error_json"]) if run["error_json"] else None, "records_at_target": len(outbox(home)),
            "graph": [{"id": s["id"], "tool": s["tool"], "needs": s["needs"], "mandatory": s["mandatory"]} for s in contract["steps"]],
            "events": [{"n": e["n"], "ms": round((e["ts"] - t0) * 1000, 1), "type": e["type"], "step": e["step_id"], "payload": e["payload"]} for e in events],
            "spans": [{"name": s["name"], "step": s["attributes"].get("step_id", ""), "tool": s["attributes"].get("tool", ""), "phase": s["attributes"].get("phase", ""),
                       "start": round((s["start_ns"] - first) / 1e6, 1), "ms": round((s["end_ns"] - s["start_ns"]) / 1e6, 1), "ok": s["status"] != "ERROR"} for s in sorted(spans, key=lambda s: s["start_ns"])]}
    finally:
        shutil.rmtree(tmp)
