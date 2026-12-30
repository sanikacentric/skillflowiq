"""Independent, deterministic verifier.

Independence rules, checked by `tests/test_verifier.py`:
* it imports nothing from the runtime, gateway, discovery or any tool implementation;
* it opens the state database read-only;
* it recomputes numbers from the source files with exact rational arithmetic, and reads side
  effects from the target itself, so it never relies on what a tool or an agent said;
* it normally runs in its own process (`python -m skillflowiq.verifier`).

No LLM is involved anywhere.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import time
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

_NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


class CheckFailed(Exception):
    pass


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _close(a: Any, b: Fraction, tol: float) -> bool:
    if isinstance(a, bool) or not isinstance(a, (int, float)):
        return False
    return abs(Fraction(a) - b) <= Fraction(tol) * max(Fraction(1), abs(b))


class Verifier:
    def __init__(self, db_path: str, key: bytes, run_id: str, roots: list[str]) -> None:
        self.db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15)
        self.db.row_factory = sqlite3.Row
        self.key, self.run_id = key, run_id
        self.roots = [Path(r).resolve() for r in roots]
        self.run = dict(self.db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone())
        self.contract = json.loads(self.run["contract_json"])
        self.inputs = json.loads(self.run["inputs_json"])
        self.steps = {r["step_id"]: dict(r) for r in self.db.execute("SELECT * FROM steps WHERE run_id=?", (run_id,))}
        self.spec = {s["id"]: s for s in self.contract["steps"]}
        self.events = [dict(r) for r in self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY n", (run_id,))]
        self.outputs: dict[str, Any] = {}

    # -- entry point -------------------------------------------------------------------------
    def verify(self, scope: list[str] | None = None) -> dict[str, Any]:
        """`scope` limits verification to the given steps (used by the pre-effect gate)."""
        start = time.perf_counter()
        steps = set(self.spec) if scope is None else set(scope)
        results: list[dict[str, Any]] = []

        def attempt(cid: str, kind: str, covers: list[str], fn: Any, correctable: bool = True) -> None:
            try:
                detail, status = fn() or "ok", "pass"
            except CheckFailed as exc:
                detail, status = str(exc), "fail"
            except Exception as exc:  # a check that cannot run is a failure, never a pass
                detail, status = f"{type(exc).__name__}: {exc}", "error"
            results.append({"id": cid, "kind": kind, "status": status, "detail": detail,
                            "covers": covers, "correctable": correctable})

        attempt("audit_chain", "structural", [], self._audit_chain, correctable=False)
        for sid in sorted(steps):
            row = self.steps[sid]
            if row["status"] != "succeeded":
                if self.spec[sid]["mandatory"]:
                    attempt(f"mandatory:{sid}", "structural", [sid],
                            lambda s=sid, r=row: self._fail(f"mandatory step {s!r} was not completed ({r['status']})"))
                continue
            attempt(f"evidence:{sid}", "structural", [sid], lambda s=sid: self._evidence(s))
            attempt(f"order:{sid}", "structural", [sid], lambda s=sid: self._order(s))
            attempt(f"policy:{sid}", "structural", [sid], lambda s=sid: self._policy(s), correctable=False)
        for sid in sorted(steps):  # needs every output, so it runs after the evidence pass
            if self.steps[sid]["status"] == "succeeded":
                attempt(f"binding:{sid}", "structural", [sid], lambda s=sid: self._binding(s))
        for check in self.contract["checks"]:
            touched = set(check["covers"]) | self._refs(check["params"])
            if not touched <= steps:
                continue
            optional = {s for s in touched if not self.spec[s]["mandatory"] and self.steps[s]["status"] != "succeeded"}
            if optional:
                continue
            attempt(check["id"], check["kind"], check["covers"],
                    lambda c=check: getattr(self, "check_" + c["kind"])(self._resolve(c["params"])))
        return {
            "run_id": self.run_id, "passed": all(r["status"] == "pass" for r in results), "checks": results,
            "scope": sorted(steps), "duration_ms": round((time.perf_counter() - start) * 1000, 3),
            "verifier_pid": os.getpid()}

    @staticmethod
    def _fail(message: str) -> None:
        raise CheckFailed(message)

    # -- structural checks -------------------------------------------------------------------
    def _audit_chain(self) -> str:
        prev = ""
        for i, e in enumerate(self.events, 1):
            parts = [e["run_id"], str(e["n"]), repr(e["ts"]), e["type"], e["step_id"], e["payload_json"], prev]
            want = hmac.new(self.key, "\x1f".join(parts).encode(), hashlib.sha256).hexdigest()
            if e["n"] != i or e["prev"] != prev or not hmac.compare_digest(want, e["mac"]):
                raise CheckFailed(f"audit chain is broken at event {i}")
            prev = e["mac"]
        if not self.events or self.events[0]["type"] != "run.created":
            raise CheckFailed("audit chain does not start with run.created")
        created = json.loads(self.events[0]["payload_json"])
        if created["contract_digest"] != _sha(self.run["contract_json"]):
            raise CheckFailed("the contract changed after the run was created")
        if created["inputs_digest"] != _sha(self.run["inputs_json"]):
            raise CheckFailed("the inputs changed after the run was created")
        return f"{len(self.events)} events"

    def _payload(self, n: int | None, type_: str, sid: str) -> dict[str, Any]:
        for e in self.events:
            if e["n"] == n and e["type"] == type_ and e["step_id"] == sid:
                return json.loads(e["payload_json"])
        raise CheckFailed(f"no {type_} event supports step {sid!r}")

    def _evidence(self, sid: str) -> str:
        row = self.steps[sid]
        done = self._payload(row["finished_n"], "step.succeeded", sid)
        if done["output_ref"] != row["output_ref"]:
            raise CheckFailed("output reference does not match the audit log")
        body = self.db.execute("SELECT body FROM evidence WHERE digest=?", (row["output_ref"],)).fetchone()
        if body is None:
            raise CheckFailed("evidence is missing")
        if _sha(body["body"]) != row["output_ref"]:
            raise CheckFailed("evidence does not match its digest")
        output = json.loads(body["body"])
        self.outputs[sid] = output
        schema = self.spec[sid].get("output_schema")
        if schema:
            error = next(iter(Draft202012Validator(schema).iter_errors(output)), None)
            if error:
                raise CheckFailed(f"output violates its schema: {error.message[:200]}")
        return row["output_ref"][:12]

    def _order(self, sid: str) -> None:
        row = self.steps[sid]
        for dep in self.spec[sid]["needs"]:
            d = self.steps[dep]
            if d["status"] != "succeeded":
                if self.spec[dep]["mandatory"]:
                    raise CheckFailed(f"dependency {dep!r} was not completed")
            elif not d["finished_n"] < row["started_n"]:
                raise CheckFailed(f"step started before its dependency {dep!r} finished")

    def _binding(self, sid: str) -> None:
        """The arguments actually used must be exactly what the contract derives from verified
        upstream outputs. This catches altered, invented and stale values."""
        row, spec = self.steps[sid], self.spec[sid]
        tools = {spec["tool"]: spec["args"]}
        if spec.get("alternate"):
            tools[spec["alternate"]["tool"]] = spec["alternate"]["args"] or spec["args"]
        if row["tool"] not in tools:
            raise CheckFailed(f"used tool {row['tool']!r}, contract requires {spec['tool']!r}")
        if _sha(row["args_json"]) != row["args_hash"]:
            raise CheckFailed("recorded arguments do not match their hash")
        if self._payload(row["started_n"], "step.started", sid)["args_hash"] != row["args_hash"]:
            raise CheckFailed("arguments do not match the audit log")
        if _sha(_canon(self._resolve(tools[row["tool"]]))) != row["args_hash"]:
            raise CheckFailed("arguments differ from what the contract derives from upstream outputs")

    def _policy(self, sid: str) -> None:
        row = self.steps[sid]
        ok = any(e["type"] == "policy.decision" and e["step_id"] == sid and e["n"] > row["started_n"]
                 and (p := json.loads(e["payload_json"]))["allowed"] and p["args_hash"] == row["args_hash"]
                 and p["tool"] == row["tool"] for e in self.events)
        adopted = self._payload(row["finished_n"], "step.succeeded", sid)["how"] == "adopted"
        if not ok and not adopted:
            raise CheckFailed("no authorization is recorded for the executed call")

    # -- reference resolution (deliberately separate from the runtime's) ---------------------
    def _refs(self, value: Any) -> set[str]:
        if isinstance(value, str):
            return {value.split(".")[1]} if value.startswith("$steps.") else set()
        items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
        return {r for v in items for r in self._refs(v)}

    def _resolve(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: self._resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._resolve(v) for v in value]
        if not isinstance(value, str) or not value.startswith("$"):
            return value
        if value == "$run.id":
            return self.run_id
        head, *path = value[1:].split(".")
        if head == "inputs":
            node: Any = self.inputs
        elif head == "steps" and path[1:2] == ["output"]:
            if path[0] not in self.outputs:
                raise CheckFailed(f"no trustworthy output for step {path[0]!r}")
            node, path = self.outputs[path[0]], path[2:]
        else:
            raise CheckFailed(f"bad reference {value!r}")
        for key in path:
            try:
                node = node[int(key)] if isinstance(node, list) else node[key]
            except (KeyError, IndexError, ValueError, TypeError):
                raise CheckFailed(f"reference {value!r} does not resolve") from None
        return node

    def _path(self, raw: str) -> Path:
        p = Path(raw)
        full = (p if p.is_absolute() else self.roots[0] / p).resolve()
        if not any(full.is_relative_to(r) for r in self.roots):
            raise CheckFailed("path is outside the allowed roots")
        return full

    # -- declared checks ---------------------------------------------------------------------
    def _column(self, path: str, column: str, group_by: str | None = None) -> dict[str, list[Fraction]]:
        out: dict[str, list[Fraction]] = {}
        with self._path(path).open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                out.setdefault(row[group_by] if group_by else "", []).append(Fraction(row[column].strip()))
        return out

    def check_csv_aggregate(self, p: dict[str, Any]) -> str:
        fns = {"sum": sum, "count": lambda v: Fraction(len(v)), "min": min, "max": max,
               "mean": lambda v: sum(v) / len(v)}
        groups = {k: Fraction(fns[p["op"]](v)) for k, v in self._column(p["path"], p["column"], p.get("group_by")).items()}
        expect, tol = p["expect"], p.get("tolerance", 1e-9)
        if p.get("group_by"):
            if set(expect) != set(groups):
                raise CheckFailed(f"groups differ: {sorted(set(expect) ^ set(groups))[:5]}")
            bad = [k for k in groups if not _close(expect[k], groups[k], tol)]
            if bad:
                raise CheckFailed(f"{p['op']}({p['column']}) for {bad[0]!r}: reported {expect[bad[0]]}, "
                                  f"recomputed {float(groups[bad[0]])}")
        elif not _close(expect, groups.get("", Fraction(0)), tol):
            raise CheckFailed(f"{p['op']}({p['column']}): reported {expect}, recomputed {float(groups.get('', 0))}")
        return f"recomputed {len(groups)} value(s)"

    def check_csv_stats(self, p: dict[str, Any]) -> str:
        v = sorted(self._column(p["path"], p["column"])[""])
        n, mean = len(v), sum(v) / len(v)
        variance = sum((x - mean) ** 2 for x in v) / (n - 1) if n > 1 else Fraction(0)
        with localcontext() as ctx:
            ctx.prec = 40
            stdev = Fraction((Decimal(variance.numerator) / Decimal(variance.denominator)).sqrt())
        median = v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
        want = {"count": Fraction(n), "mean": mean, "stdev": stdev, "median": median, "min": v[0], "max": v[-1]}
        for name, true in want.items():
            if name in p["expect"] and not _close(p["expect"][name], true, p.get("tolerance", 1e-9)):
                raise CheckFailed(f"{name}: reported {p['expect'][name]}, recomputed {float(true)}")
        return f"recomputed statistics over {n} rows"

    def check_file_digest(self, p: dict[str, Any]) -> str:
        actual = hashlib.sha256(self._path(p["path"]).read_bytes()).hexdigest()
        if actual != p["expect"]:
            raise CheckFailed(f"file digest is {actual[:12]}, evidence says {str(p['expect'])[:12]}")
        return actual[:12]

    def check_artifact_contains(self, p: dict[str, Any]) -> str:
        text = self._path(p["path"]).read_text(encoding="utf-8")
        numbers = [Fraction(m) for m in _NUMBER.findall(text)]
        values = [x for v in p["values"] for x in (v.values() if isinstance(v, dict) else [v])]
        for v in values:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                if not any(_close(v, n, p.get("tolerance", 1e-9)) for n in numbers):
                    raise CheckFailed(f"the artifact does not contain the verified value {v}")
            elif str(v) not in text:
                raise CheckFailed(f"the artifact does not contain {str(v)[:60]!r}")
        return f"{len(values)} value(s) present"

    def check_repo_line_count(self, p: dict[str, Any]) -> str:
        base, files, lines = self._path(p["path"]), 0, 0
        for f in base.rglob("*"):
            rel = f.relative_to(base)
            if f.is_file() and not f.is_symlink() and f.suffix in p["suffixes"] and not any(
                    x.startswith(".") or x in ("node_modules", "__pycache__") for x in rel.parts):
                files += 1
                data = f.read_bytes()
                lines += data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        if (files, lines) != (p["expect_files"], p["expect_lines"]):
            raise CheckFailed(f"reported {p['expect_files']} files/{p['expect_lines']} lines, recounted {files}/{lines}")
        return f"{files} files, {lines} lines"

    def check_expr(self, p: dict[str, Any]) -> str:
        left, right = p["left"], p["right"]
        if p["op"] == "sum_equals":
            left = sum(Fraction(x) for x in (left.values() if isinstance(left, dict) else left))
            ok = _close(right, left, p.get("tolerance", 1e-9))
        else:
            ok = {"eq": left == right, "le": left <= right, "ge": left >= right}[p["op"]]
        if not ok:
            raise CheckFailed(f"{p['op']} does not hold: {str(p['left'])[:60]} vs {str(p['right'])[:60]}")
        return p["op"]

    def check_sqlite_effect_count(self, p: dict[str, Any]) -> str:
        """Read the target system directly. Works for the bundled outbox; other targets need a new kind."""
        path = self._path(p["db"])
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15) as db:
            bodies = [r[0] for r in db.execute("SELECT body FROM records WHERE channel=? AND reference=?",
                                               (p["channel"], p["reference"]))]
        n = len(bodies)
        if n != p.get("expect", 1):
            raise CheckFailed(f"target holds {n} matching records, expected {p.get('expect', 1)}")
        if "body" in p and any(b != p["body"] for b in bodies):
            raise CheckFailed("the record at the target does not have the verified content")
        return f"{n} record(s) at the target"


def run_request(request: dict[str, Any]) -> dict[str, Any]:
    key = Path(request["key_path"]).read_bytes()
    verifier = Verifier(request["db"], key, request["run_id"], request["roots"])
    try:
        return verifier.verify(request.get("scope"))
    finally:
        verifier.db.close()


if __name__ == "__main__":
    json.dump(run_request(json.load(sys.stdin)), sys.stdout)
