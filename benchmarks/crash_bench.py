"""Track 2, deterministic runtime: real SIGKILL at each point, then recovery in a fresh process.

The oracle is the target database, read directly. It is never the runtime's own ledger.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from benchmarks.common import ROOT, save

REPEATS = 5
POINTS = ["before_intent", "after_intent", "after_effect", "after_record", "in_verify"]
CONTRACTS = {
    "key": "idempotency: key, key_param: idempotency_key}",
    "readback": "idempotency: readback, readback: {tool: workbench/find_record, args: {channel: channel, reference: reference}}}",
    "none": "idempotency: none}"}


def _baseline(home: str, key: str | None, die: str | None) -> None:
    """A conventional script: same tools, no durable state. It starts over after a crash."""
    from helpers import CSV
    from mcp import Client

    from skillflowiq.workbench import build_server

    async def go() -> None:
        ws = Path(home) / "workspace"
        async with Client(build_server(ws, ws / "outbox.db")) as c:
            args = {"path": CSV["path"], "column": "amount"}
            total = (await c.call_tool("csv_total", args)).structured_content["total"]
            rep = (await c.call_tool("write_report", {"path": CSV["report"], "title": "t", "facts": {"Total": total}})).structured_content
            if die == "before_effect":
                os.kill(os.getpid(), signal.SIGKILL)
            extra = {"idempotency_key": key} if key else {}
            await c.call_tool("publish_record", {"channel": "finance", "reference": "job-1", "body": rep["sha256"], **extra})
            if die == "after_effect":
                os.kill(os.getpid(), signal.SIGKILL)
    asyncio.run(go())


def baseline_trial(template: Path, key: str | None, die: str) -> dict[str, Any]:
    from helpers import outbox
    home = Path(tempfile.mkdtemp()) / "home"
    shutil.copytree(template, home)
    ctx = multiprocessing.get_context("spawn")
    codes = []
    for point in (die, None):
        p = ctx.Process(target=_baseline, args=(str(home), key, point))
        p.start()
        p.join()
        codes.append(p.exitcode)
    n = len(outbox(home))
    shutil.rmtree(home.parent)
    assert codes == [-signal.SIGKILL, 0], codes
    return {"status": "completed", "records": n, "recovery_ms": None}


def engine_trial(template: Path, contract: str, point: str) -> dict[str, Any]:
    from helpers import CSV, edit, outbox, service
    home = Path(tempfile.mkdtemp()) / "home"
    shutil.copytree(template, home)
    edit(home / "policy.yaml", CONTRACTS["key"], CONTRACTS[contract])
    if contract == "readback":  # the Skill must be allowed to use the lookup tool
        pass

    async def create() -> str:
        async with service(home) as svc:
            return svc.engine.create_run("csv-metrics-report", CSV)

    async def recover(run_id: str) -> tuple[str, float]:
        async with service(home) as svc:
            start = time.perf_counter()
            out = await svc.engine.execute(run_id)
            return out["status"], (time.perf_counter() - start) * 1000

    run_id = asyncio.run(create())
    tool = "gate" if point == "in_verify" else "workbench/publish_record"
    proc = subprocess.run([sys.executable, str(ROOT / "tests/crash_child.py"), str(home), run_id, tool, point], capture_output=True)
    assert proc.returncode == -signal.SIGKILL, proc.stderr.decode()
    status, ms = asyncio.run(recover(run_id))
    n = len(outbox(home))
    shutil.rmtree(home.parent)
    return {"status": status, "records": n, "recovery_ms": round(ms, 1)}


def main() -> dict[str, Any]:
    from helpers import new_home
    template = new_home(Path(tempfile.mkdtemp()))
    jobs: list[tuple[str, str, str, Any]] = []
    for point in ("before_effect", "after_effect"):
        jobs += [("restart, no key", "-", point, lambda p=point: baseline_trial(template, None, p))] * REPEATS
        jobs += [("restart, stable key", "key", point, lambda p=point: baseline_trial(template, "job-1", p))] * REPEATS
    for contract in CONTRACTS:
        for point in POINTS:
            jobs += [("SkillFlowIQ", contract, point, lambda c=contract, p=point: engine_trial(template, c, p))] * REPEATS
    with ThreadPoolExecutor(2) as pool:
        done = list(pool.map(lambda j: {"system": j[0], "tool_contract": j[1], "killed_at": j[2], **j[3]()}, jobs))
    rows = []
    for key in dict.fromkeys((d["system"], d["tool_contract"], d["killed_at"]) for d in done):
        g = [d for d in done if (d["system"], d["tool_contract"], d["killed_at"]) == key]
        times = [d["recovery_ms"] for d in g if d["recovery_ms"] is not None]
        rows.append({"system": key[0], "tool_contract": key[1], "killed_at": key[2], "trials": len(g),
                     "completed": sum(d["status"] == "completed" for d in g),
                     "reported_unknown": sum(d["status"] == "indeterminate" for d in g),
                     "duplicates": sum(d["records"] > 1 for d in g), "missing_but_claimed": sum(d["records"] == 0 and d["status"] == "completed" for d in g),
                     "recovery_ms_median": sorted(times)[len(times) // 2] if times else None})
    out = {"kind": "deterministic runtime, real SIGKILL", "repeats": REPEATS, "rows": rows, "trials": done}
    save("crash", out, rows)
    shutil.rmtree(template.parent)
    return out


if __name__ == "__main__":
    main()
