"""Track 6: latency, CPU and memory. Real stdio MCP server; depends on the machine."""

from __future__ import annotations

import asyncio
import json
import os
import platform
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import psutil

from benchmarks.common import percentile, save

N = 30


async def plain(home: Path) -> list[float]:
    """The same six tool calls with nothing around them."""
    from helpers import CSV
    from mcp import Client, StdioServerParameters
    ws = home / "workspace"
    out = []
    params = StdioServerParameters(command=sys.executable, args=["-m", "skillflowiq.workbench", "--root", str(ws), "--outbox", str(ws / "outbox.db")])
    async with Client(params) as c:
        async def call(name: str, **a: Any) -> dict[str, Any]:
            return (await c.call_tool(name, a)).structured_content
        for i in range(N + 1):
            start = time.perf_counter()
            await call("csv_profile", path=CSV["path"])
            total, groups, stats = await asyncio.gather(
                call("csv_total", path=CSV["path"], column="amount"),
                call("csv_aggregate", path=CSV["path"], column="amount", op="sum", group_by="region"),
                call("describe_column", path=CSV["path"], column="amount"))
            rep = await call("write_report", path=CSV["report"], title="t", facts={"Total": total["total"], "Sum": groups["groups"], "Statistics": stats})
            await call("publish_record", channel="c", reference=f"p{i}", body=rep["sha256"])
            out.append((time.perf_counter() - start) * 1000)
    return out[1:]


async def engine(home: Path, **config: Any) -> list[float]:
    from helpers import CSV, service
    out = []
    sync = config.pop("sync", "FULL")
    async with service(home, in_process=False, **config) as svc:
        svc.store.db.execute(f"PRAGMA synchronous={sync}")
        for _ in range(N + 1):
            start = time.perf_counter()
            r = await svc.engine.execute(svc.engine.create_run("csv-metrics-report", CSV))
            assert r["status"] == "completed"
            out.append((time.perf_counter() - start) * 1000)
    return out[1:]


def server_memory(home: Path) -> dict[str, float]:
    """Resident memory of the idle MCP server and of its downstream workbench process."""
    proc = subprocess.Popen([sys.executable, "-m", "skillflowiq.cli", "serve", "--home", str(home)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert proc.stdin and proc.stdout
    proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "bench", "version": "0"}}}) + "\n").encode())
    proc.stdin.flush()
    proc.stdout.readline()
    p = psutil.Process(proc.pid)
    kids = p.children(recursive=True)
    out = {"server_rss_mib": round(p.memory_info().rss / 2**20, 1), "workbench_rss_mib": round(sum(k.memory_info().rss for k in kids) / 2**20, 1)}
    proc.stdin.close()
    proc.wait(10)
    return out


def main() -> dict[str, Any]:
    from helpers import new_home
    tmp = Path(tempfile.mkdtemp())
    template = new_home(tmp)
    rows = []
    cases: list[tuple[str, Any]] = [
        ("plain MCP calls", plain), ("engine, no verification", lambda h: engine(h, verify="off")),
        ("engine, verifier in-process", lambda h: engine(h, verify="inproc")),
        ("engine, verifier in-process, no fsync per commit", lambda h: engine(h, verify="inproc", sync="NORMAL")),
        ("engine, verifier in its own process (default)", lambda h: engine(h, verify="process"))]
    for i, (name, fn) in enumerate(cases):
        home = tmp / f"h{i}"
        shutil.copytree(template, home)
        cpu0, kids0 = time.process_time(), resource.getrusage(resource.RUSAGE_CHILDREN)
        times = asyncio.run(fn(home))
        kids1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu = time.process_time() - cpu0 + kids1.ru_utime + kids1.ru_stime - kids0.ru_utime - kids0.ru_stime
        rows.append({"case": name, "runs": N, "p50_ms": round(percentile(times, .5), 1), "p95_ms": round(percentile(times, .95), 1),
                     "cpu_ms_per_run_incl_children": round(cpu * 1000 / (N + 1), 1)})
    for r in rows:
        r["times_plain"] = round(r["p50_ms"] / rows[0]["p50_ms"], 2)
    out = {"kind": "measured on this machine", "machine": {"python": platform.python_version(), "cpus": os.cpu_count(), "system": platform.system()},
           "workflow": "csv-metrics-report: 6 tool calls, 240 rows, one gate and one final verification", "rows": rows,
           "memory": {**server_memory(template), "peak_child_rss_mib": round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024, 1)}}
    save("overhead", out, rows)
    shutil.rmtree(tmp)
    return out


if __name__ == "__main__":
    print(json.dumps(main(), indent=1))
