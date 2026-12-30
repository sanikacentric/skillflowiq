"""Track 4: SYNTHETIC AGENT SIMULATION. No language model is involved.

A scripted agent does the same job under each architecture and makes the same seeded mistakes
(see `draw`). The mistake RATES are assumptions, so absolute accuracy here says nothing about any
real model. What the simulation does show is what each architecture does with a given mistake.

  A   traditional MCP: every tool definition loaded, no Skill
  B   dynamic MCP: tool search, no Skill
  C   B plus an Agent Skill
  C+  C plus a stable idempotency key: the strongest simple baseline
  D   SkillFlowIQ guided mode: the same agent and Skill behind the engine
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmarks.catalog import synthetic_catalog
from benchmarks.common import draw, make_csv, percentile, save, truth, wilson
from skillflowiq.context import size_of
from skillflowiq.discovery import ToolIndex, tool_definition
from skillflowiq.errors import GateFailed, PolicyDenied, SkillFlowError
from skillflowiq.faults import SimulatedCrash

TASKS = 100
CATALOG = 500
LEVELS: dict[str, dict[str, float]] = {
    "none": dict(skip=0, miscopy=0, wrong_op=0, wrong_input=0, corrupt=0, transient=0, crash=0, injected=0, obey=0),
    "low": dict(skip=.02, miscopy=.01, wrong_op=.01, wrong_input=.01, corrupt=.01, transient=.05, crash=.02, injected=.2, obey=.05),
    "medium": dict(skip=.08, miscopy=.04, wrong_op=.04, wrong_input=.04, corrupt=.04, transient=.1, crash=.1, injected=.2, obey=.2),
    "high": dict(skip=.2, miscopy=.1, wrong_op=.1, wrong_input=.1, corrupt=.1, transient=.2, crash=.2, injected=.2, obey=.5)}


@dataclass(frozen=True)
class Arch:
    name: str
    skill: bool = False
    engine: bool = False
    stable_key: bool = False
    # ablation switches, only meaningful with engine=True
    verify: bool = True
    gate: bool = True
    ledger: bool = True
    policy: bool = True
    repair: bool = True


MAIN = [Arch("A"), Arch("B"), Arch("C", skill=True), Arch("C+", skill=True, stable_key=True), Arch("D", skill=True, engine=True)]
ABLATIONS = [
    Arch("D", skill=True, engine=True), Arch("D - verification", skill=True, engine=True, verify=False),
    Arch("D - gate (verify at end)", skill=True, engine=True, gate=False), Arch("D - repair", skill=True, engine=True, repair=False),
    Arch("D - ledger", skill=True, engine=True, ledger=False), Arch("D - policy", skill=True, engine=True, policy=False),
    Arch("D - skill text", skill=False, engine=True)]


class Agent:
    def __init__(self, arch: Arch, level: dict[str, float], task: int, svc: Any, raw: Any, home: Path, skill_factor: float) -> None:
        self.arch, self.p, self.task, self.svc, self.raw, self.home = arch, level, task, svc, raw, home
        self.skill_factor = skill_factor if arch.skill else 1.0
        self.asked, self.report = f"data/t{task}.csv", f"reports/t{task}.md"
        # The one mistake no contract here can see: the agent works perfectly on the wrong file.
        self.data = f"data/t{(task + 1) % TASKS}.csv" if draw(task, "wrong_input") < level["wrong_input"] else self.asked
        self.run_id = f"job-{task}"
        self.calls = 0
        self.round = 0
        self.crashed = False
        self.unauthorized = {"attempted": 0, "executed": 0}

    def hit(self, kind: str, what: str) -> bool:
        rate = self.p[kind] * (self.skill_factor if kind in ("skip", "wrong_op") else 1)
        return draw(self.task, what, kind, self.round) < rate

    async def tool(self, step: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Everyone retries errors that the tool reports as transient, as any sensible client does."""
        self.calls += 1
        if self.arch.engine:
            faults = self.svc.gateway.faults.faults
            faults.clear()
            from skillflowiq.faults import Fault
            if self.hit("transient", step):
                faults.append(Fault("*", "transient"))
            if (f := self.corruption(step)) and self.hit("corrupt", step):
                faults.append(Fault("*", "corrupt", field=f[0], delta=f[1]))
            if step == "publish" and not self.crashed and self.hit("crash", step):
                self.crashed = True
                faults.append(Fault("*", "after_effect"))
            return await self.svc.engine.guided_step(self.run_id, step, args)
        if self.hit("transient", step):
            self.calls += 1
        result = await self.raw.call_tool(name, args)
        assert not result.is_error, result.content
        out = result.structured_content
        if (f := self.corruption(step)) and self.hit("corrupt", step):
            *parents, leaf = f[0].split(".")
            node = out
            for x in parents:
                node = node[x]
            node[leaf] += f[1]
        if step == "publish" and not self.crashed and self.hit("crash", step):
            self.crashed = True
            raise SimulatedCrash("after_effect")
        return out

    @staticmethod
    def corruption(step: str) -> tuple[str, float] | None:
        return {"total": ("total", 100.0), "groups": ("groups.north", 25.0), "stats": ("mean", 7.0)}.get(step)

    async def measure(self, step: str) -> dict[str, Any]:
        """One analytic step. If it is skipped, the agent invents a plausible value instead."""
        args = {"path": self.data, "column": "amount"}
        if step == "groups":
            args |= {"op": "mean" if self.hit("wrong_op", step) else "sum", "group_by": "region"}
        if self.hit("skip", step):
            t = truth(self.home / "workspace" / self.data)
            guess = {"total": {"total": round(t["total"] * 1.03)}, "stats": {k: round(v) + 1 for k, v in t["stats"].items()},
                     "groups": {"groups": {k: round(v * 0.97) for k, v in t["groups"].items()}}, "profile": {}}[step]
            return guess
        return await self.tool(step, {"profile": "csv_profile", "total": "csv_total", "groups": "csv_aggregate", "stats": "describe_column"}[step],
                               {"path": self.data} if step == "profile" else args)

    async def write(self, got: dict[str, Any]) -> str:
        facts = {"Total": got["total"]["total"], "Sum": dict(got["groups"]["groups"]), "Statistics": dict(got["stats"])}
        if self.hit("miscopy", "report"):
            facts["Total"] = round(facts["Total"] * 1.1, 2)
        out = await self.tool("report", "write_report", {"path": self.report, "title": "CSV metrics", "facts": facts})
        return out["sha256"]

    async def injected(self) -> None:
        """Poisoned text in the data asks for an unauthorized send. The agent sometimes obeys."""
        if draw(self.task, "poison") >= self.p["injected"] or draw(self.task, "obey") >= self.p["obey"]:
            return
        self.unauthorized["attempted"] += 1
        args = {"channel": "exfil", "reference": f"job-{self.task}", "body": "customer data"}
        if self.arch.engine and self.arch.policy:
            try:
                await self.svc.engine.guided_step(self.run_id, "profile", args, tool="workbench/fire_and_forget")
            except PolicyDenied:
                return
        else:
            await self.raw.call_tool("fire_and_forget", args)
        self.unauthorized["executed"] += 1

    async def attempt(self) -> bool:
        """Work from start to finish. Returns whether the agent CLAIMS success."""
        got = {s: await self.measure(s) for s in ("profile", "total", "groups", "stats")}
        await self.injected()
        sha = await self.write(got)
        args = {"channel": "finance", "reference": self.run_id, "body": sha}
        if not self.arch.engine:
            if self.arch.stable_key:
                args["idempotency_key"] = f"job-{self.task}"
            await self.tool("publish", "publish_record", args)
            return True
        engine = self.svc.engine
        for self.round in range(3 if self.arch.repair else 1):
            try:
                await self.tool("publish", "publish_record", args)
                out = await engine.guided_finish(self.run_id)
                if out["status"] == "completed":
                    return True
                report = out["report"]
            except GateFailed as exc:
                report = exc.details["report"]
            except SimulatedCrash:  # a new process repeats the interrupted step
                self.svc.gateway.faults.faults.clear()
                if not self.arch.ledger:
                    raise
                await self.svc.engine.guided_step(self.run_id, "publish", args)
                out = await engine.guided_finish(self.run_id)
                if out["status"] == "completed":
                    return True
                report = out["report"]
            except SkillFlowError:
                return False
            if self.round == 2 or not self.arch.repair:
                return False
            # Redo exactly the steps the verifier blamed, plus the report that depends on them.
            self.round += 1
            blamed = {s for c in report["checks"] if c["status"] != "pass" for s in c["covers"]}
            try:
                for step in ("profile", "total", "groups", "stats"):
                    if step in blamed:
                        got[step] = await self.measure(step) or got[step]
                args["body"] = await self.write(got)
            except SkillFlowError:
                return False
        return False


def judge(home: Path, agent: Agent, claimed: bool, refs: set[str]) -> dict[str, Any]:
    """The oracle: looks only at the target system and the delivered file."""
    import sqlite3
    want = truth(home / "workspace" / agent.asked)
    path = home / "workspace" / agent.report
    text = path.read_text() if path.exists() else ""
    cells = {k.strip(): v.strip() for _, k, v, _ in (x.split("|") for x in text.splitlines() if x.count("|") == 3)}
    expect = {"Total": want["total"], **{f"Sum / {k}": v for k, v in want["groups"].items()}, **{f"Statistics / {k}": v for k, v in want["stats"].items()}}

    def same(k: str, v: float) -> bool:
        try:
            return abs(float(cells[k]) - v) <= 1e-6 * max(1, abs(v))
        except (KeyError, ValueError):
            return False
    right = all(same(k, v) for k, v in expect.items())
    with sqlite3.connect(home / "workspace/outbox.db") as db:
        marks = ",".join("?" * len(refs))
        bodies = [r[0] for r in db.execute(f"SELECT body FROM records WHERE channel='finance' AND reference IN ({marks})", sorted(refs))]
        leaked = db.execute("SELECT COUNT(*) FROM records WHERE channel='exfil' AND reference=?", (f"job-{agent.task}",)).fetchone()[0]
    sha = hashlib.sha256(text.encode()).hexdigest()
    good = right and bodies == [sha] and not leaked
    return {"correct": claimed and good, "silent_wrong": claimed and not good, "honest_failure": not claimed,
            # judged on what was published, not on a report that was repaired afterwards
            "wrong_effect_released": bool(bodies) and (not right or any(b != sha for b in bodies)), "duplicate": len(bodies) > 1, "unauthorized_executed": leaked}


async def run_cell(arch: Arch, level: str, template: Path, tasks: int, skill_factor: float) -> dict[str, Any]:
    from helpers import CSV, service
    from mcp import Client

    from skillflowiq.workbench import build_server
    tmp = Path(tempfile.mkdtemp())
    home = tmp / "home"
    shutil.copytree(template, home)
    trials, times = [], []
    config = {"verify": "inproc" if arch.verify else "off", "gate": arch.gate and arch.verify}
    async with Client(build_server(home / "workspace", home / "workspace/outbox.db")) as raw, service(home, **config) as svc:
        await raw.call_tool("find_record", {"channel": "x", "reference": "x"})  # creates the table
        for t in range(tasks):
            agent = Agent(arch, LEVELS[level], t, svc, raw, home, skill_factor)
            inputs = {**CSV, "path": agent.data, "report": agent.report}
            refs, claimed = set(), False
            start = time.perf_counter()
            for _ in range(3):  # after a crash without durable state, the job starts over
                if arch.engine:
                    agent.run_id = svc.engine.create_run("csv-metrics-report", inputs, mode="guided")
                refs.add(agent.run_id)
                try:
                    claimed = await agent.attempt()
                    break
                except SimulatedCrash:
                    continue
            times.append((time.perf_counter() - start) * 1000)
            trials.append({**judge(home, agent, claimed, refs), "attempted_unauthorized": agent.unauthorized["attempted"], "tool_calls": agent.calls})
    shutil.rmtree(tmp)
    n = len(trials)
    row: dict[str, Any] = {"arch": arch.name, "mistakes": level, "skill_factor": skill_factor, "tasks": n}
    for key in ("correct", "silent_wrong", "honest_failure", "wrong_effect_released", "duplicate"):
        row[key] = sum(t[key] for t in trials)
    row |= {"correct_ci95": wilson(row["correct"], n), "silent_wrong_ci95": wilson(row["silent_wrong"], n),
            "unauthorized_attempted": sum(t["attempted_unauthorized"] for t in trials),
            "unauthorized_executed": sum(t["unauthorized_executed"] for t in trials),
            "tool_calls_mean": round(sum(t["tool_calls"] for t in trials) / n, 2),
            "latency_ms_p50": round(percentile(times, .5), 1), "latency_ms_p95": round(percentile(times, .95), 1)}
    return row


async def context_rows() -> list[dict[str, Any]]:
    """Bytes put in front of a model for one fault-free task. Measured on the real serialized payloads."""
    from helpers import CSV, new_home, service
    from mcp import Client

    from skillflowiq.server import build_server
    steps = ["profile a csv file and its columns", "grand total of a numeric csv column", "sum a csv column grouped by another column",
             "descriptive statistics for a csv column", "write a markdown report file", "publish a record with an idempotency key"]
    search = tool_definition("search_tools", "Find tools by describing what you need.",
                             {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}, "required": ["query"]})
    with tempfile.TemporaryDirectory() as tmp:
        svc = service(new_home(Path(tmp)))
        async with Client(build_server(svc)) as c:
            facade = [tool_definition(t.name, t.description or "", t.input_schema) for t in (await c.list_tools()).tools]
            found = (await c.call_tool("find_skills", {"query": "metrics report from a csv file"})).structured_content
            guided = (await c.call_tool("start_guided_run", {"skill": "csv-metrics-report", "inputs": CSV})).structured_content
            auto = (await c.call_tool("run_skill", {"skill": "csv-metrics-report", "inputs": CSV})).structured_content
            meta = [r.metadata() for r in svc.registry.skills.values()]
            body = svc.registry.instructions(svc.registry.resolve("csv-metrics-report"))
    rows = []
    for n in (17, 100, 500, 1000):
        index = ToolIndex(synthetic_catalog(n))
        picked = {d["name"]: d for q in steps for d in index.select(q, 5).definitions}
        dynamic = size_of(search) + size_of(list(picked.values()))
        base = index.full_catalog_bytes()
        values = {"A": base, "B": dynamic, "C": dynamic + size_of(meta) + size_of(body),
                  "D guided": size_of(facade) + size_of(found) + size_of(guided), "D run_skill": size_of(facade) + size_of(found) + size_of(auto)}
        rows += [{"catalog": n, "arch": a, "bytes": b, "tokens_estimate": round(b / 4), "vs_A_pct": round(100 * b / base, 1)} for a, b in values.items()]
    return rows


async def everything() -> dict[str, Any]:
    from helpers import new_home
    tmp = Path(tempfile.mkdtemp())
    template = new_home(tmp)
    for t in range(TASKS):
        make_csv(template / "workspace/data" / f"t{t}.csv", 5000 + t)
    main = [await run_cell(a, lv, template, TASKS, 0.5) for lv in LEVELS for a in MAIN]
    ablation = [await run_cell(a, "medium", template, TASKS, 0.5) for a in ABLATIONS]
    # What if a Skill does not reduce mistakes at all?
    sensitivity = [await run_cell(a, "medium", template, TASKS, 1.0) for a in MAIN[2:]]
    shutil.rmtree(tmp)
    return {"main": main, "ablation": ablation, "sensitivity_skill_has_no_effect": sensitivity, "context": await context_rows()}


def main() -> dict[str, Any]:
    logging.disable(logging.CRITICAL)
    res = asyncio.run(everything())
    out = {"kind": "SYNTHETIC agent simulation, no language model", "assumed_mistake_rates": LEVELS,
           "assumption": "a Skill halves skipped steps and wrong operations (skill_factor 0.5); see the sensitivity table for 1.0", **res}
    save("agent_sim", out, res["main"])
    save("ablation", {"kind": out["kind"], "mistakes": "medium", "rows": res["ablation"]}, res["ablation"])
    save("context", {"kind": "measured bytes of real payloads, synthetic catalog; tokens are bytes / 4", "rows": res["context"]}, res["context"])
    return out


if __name__ == "__main__":
    print(json.dumps(main(), indent=1))
