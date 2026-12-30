"""Track 3, deterministic: how often the verifier is wrong, against a labelled set of changes.

Good runs are really executed, then changed. Each change is labelled by whether the result is still
correct. Classes marked `outside` are ones the contract cannot see by design; they are included so
that the false-negative rate is honest.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Callable

from benchmarks.common import make_csv, save, wilson

RUNS = 20


def _state(home: Path, sql: str) -> None:
    with sqlite3.connect(home / ".state/state.db") as db:
        assert db.execute(sql).rowcount > 0, sql


def _outbox(home: Path, sql: str) -> None:
    with sqlite3.connect(home / "workspace/outbox.db") as db:
        assert db.execute(sql).rowcount > 0, sql


def _report(home: Path, fn: Callable[[str], str]) -> None:
    p = home / "workspace/reports/s.md"
    old = p.read_text()
    p.write_text(fn(old))
    assert p.read_text() != old


def _data(home: Path, fn: Callable[[str], str]) -> None:
    p = home / "workspace/data/sales.csv"
    p.write_text(fn(p.read_text()))


# (name, group, is the result still correct?, change applied after the run)
CHANGES: list[tuple[str, str, bool, Callable[[Path], None]]] = [
    ("audit event edited", "state", False, lambda h: _state(h, "UPDATE events SET payload_json='{}' WHERE type='step.started' AND step_id='total'")),
    ("audit event deleted", "state", False, lambda h: _state(h, "DELETE FROM events WHERE type='policy.decision' AND step_id='groups'")),
    ("audit tail truncated", "state", False, lambda h: _state(h, "DELETE FROM events WHERE n > 10")),
    ("evidence deleted", "state", False, lambda h: _state(h, "DELETE FROM evidence WHERE digest=(SELECT output_ref FROM steps WHERE step_id='stats')")),
    ("evidence value changed", "state", False, lambda h: _state(h, "UPDATE evidence SET body=replace(body,'\"rows\":60','\"rows\":61') WHERE body LIKE '%\"total\"%'")),
    ("step marked as not run", "state", False, lambda h: _state(h, "UPDATE steps SET status='pending' WHERE step_id='profile'")),
    ("arguments changed", "state", False, lambda h: _state(h, "UPDATE steps SET args_json=replace(args_json,'amount','id') WHERE step_id='total'")),
    ("contract edited", "state", False, lambda h: _state(h, "UPDATE runs SET contract_json=replace(contract_json,'\"tolerance\"','\"x\"')||' '")),
    ("report number changed", "artifact", False, lambda h: _report(h, lambda t: t.replace("| Total | ", "| Total | 1"))),
    ("report row removed", "artifact", False, lambda h: _report(h, lambda t: "\n".join(x for x in t.splitlines() if "mean" not in x) + "\n")),
    ("effect duplicated", "effect", False, lambda h: _outbox(h, "INSERT INTO records(channel,reference,body) SELECT channel,reference,body FROM records")),
    ("effect missing", "effect", False, lambda h: _outbox(h, "DELETE FROM records")),
    ("effect body wrong", "effect", False, lambda h: _outbox(h, "UPDATE records SET body='something else'")),
    ("extra effect on another channel", "outside", False, lambda h: _outbox(h, "INSERT INTO records(channel,reference,body) VALUES('other','x','leak')")),
    ("nothing changed", "benign", True, lambda h: None),
    ("source rows reordered", "benign", True, lambda h: _data(h, lambda t: "\n".join([t.splitlines()[0], *reversed(t.splitlines()[1:])]) + "\n")),
    ("unrelated file added", "benign", True, lambda h: (h / "workspace/data/notes.txt").write_text("hello") and None),
    ("source legitimately appended later", "benign", True, lambda h: _data(h, lambda t: t + "9999,north,10.00\n")),
]

# Wrong before or while running, so the audit trail is internally consistent.
LIVE: list[tuple[str, str, bool, dict[str, Any]]] = [
    ("tool total off by 0.01", "tool output", False, {"tool": "csv_total", "field": "total", "delta": 0.01}),
    ("tool group sum wrong", "tool output", False, {"tool": "csv_aggregate", "field": "groups.north", "delta": 5}),
    ("tool stdev wrong", "tool output", False, {"tool": "describe_column", "field": "stdev", "delta": 0.5}),
    ("tool row count wrong", "outside", False, {"tool": "csv_profile", "field": "rows", "delta": 1}),
    ("tool rounding within tolerance", "benign", True, {"tool": "csv_total", "field": "total", "delta": 1e-9}),
    ("tool rounds stdev to 6 decimals", "benign", True, {"tool": "describe_column", "field": "stdev", "delta": 3e-7}),
]


async def _execute(home: Path, *faults: Any) -> dict[str, Any]:
    from helpers import CSV, service
    async with service(home, *faults) as svc:
        return await svc.engine.execute(svc.engine.create_run("csv-metrics-report", CSV))


async def _recheck(home: Path) -> bool:
    from helpers import service
    svc = service(home)
    return bool((await svc.engine.verify(svc.store.runs()[0]["run_id"]))["passed"])


async def _wrong_file(home: Path) -> bool:
    """The user meant sales.csv, the agent passed another valid file. Every check is satisfied."""
    from helpers import CSV, service
    make_csv(home / "workspace/data/other.csv", 1)
    async with service(home) as svc:
        out = await svc.engine.execute(svc.engine.create_run("csv-metrics-report", {**CSV, "path": "data/other.csv"}))
    return out["status"] == "completed"


async def collect() -> list[dict[str, Any]]:
    from helpers import edit, new_home

    from skillflowiq.faults import Fault
    tmp = Path(tempfile.mkdtemp())
    trials: list[dict[str, Any]] = []
    for i in range(RUNS):
        base = new_home(tmp / f"b{i}")
        make_csv(base / "workspace/data/sales.csv", 1000 + i)
        fresh = tmp / f"f{i}"
        shutil.copytree(base, fresh)
        assert (await _execute(base))["status"] == "completed"
        for j, (name, group, good, change) in enumerate(CHANGES):
            home = tmp / f"c{i}_{j}"
            shutil.copytree(base, home)
            change(home)
            trials.append({"class": name, "group": group, "correct": good, "accepted": await _recheck(home)})
            shutil.rmtree(home)
        for j, (name, group, good, f) in enumerate(LIVE):
            home = tmp / f"l{i}_{j}"
            shutil.copytree(fresh, home)
            # corrections off, so the first verdict is what gets measured
            edit(home / "skills/csv-metrics-report/skillflow.contract.yaml", "max_corrective: 1", "max_corrective: 0")
            from skillflowiq.registry import SkillRegistry
            SkillRegistry([home / "skills"]).write_lock(home / "skills.lock.json")
            out = await _execute(home, Fault("workbench/" + f["tool"], "corrupt", field=f["field"], delta=f["delta"]))
            trials.append({"class": name, "group": group, "correct": good, "accepted": out["status"] == "completed"})
            shutil.rmtree(home)
        trials.append({"class": "wrong input file chosen", "group": "outside", "correct": False, "accepted": await _wrong_file(fresh)})
    shutil.rmtree(tmp)
    return trials


def main() -> dict[str, Any]:
    trials = asyncio.run(collect())
    rows = []
    for name in dict.fromkeys(t["class"] for t in trials):
        g = [t for t in trials if t["class"] == name]
        rows.append({"class": name, "group": g[0]["group"], "result_is_correct": g[0]["correct"], "trials": len(g),
                     "accepted": sum(t["accepted"] for t in g), "verdict_right": sum(t["accepted"] == t["correct"] for t in g)})
    good, bad = [t for t in trials if t["correct"]], [t for t in trials if not t["correct"]]
    covered = [t for t in bad if t["group"] != "outside"]
    fp, fn, fnc = sum(not t["accepted"] for t in good), sum(t["accepted"] for t in bad), sum(t["accepted"] for t in covered)
    out = {"kind": "deterministic, labelled changes to really executed runs", "runs": RUNS,
           "false_positive": {"k": fp, "n": len(good), "pct": round(100 * fp / len(good), 1), "ci95": wilson(fp, len(good))},
           "false_negative_all": {"k": fn, "n": len(bad), "pct": round(100 * fn / len(bad), 1), "ci95": wilson(fn, len(bad))},
           "false_negative_covered": {"k": fnc, "n": len(covered), "pct": round(100 * fnc / len(covered), 1), "ci95": wilson(fnc, len(covered))},
           "note": "The class mix is chosen by the author, so pooled rates describe this set and not the real world.", "rows": rows}
    save("verifier", out, rows)
    return out


if __name__ == "__main__":
    print(json.dumps(main(), indent=1))
