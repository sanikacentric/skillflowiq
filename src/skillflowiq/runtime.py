"""Durable, dependency-aware execution with verification-gated side effects.

This is an application-level runtime. The MCP Tasks extension (see tasks_ext.py) is only the wire
protocol for observing it: MCP itself does not checkpoint, retry or de-duplicate anything.

Order of events for a step with an external effect:

    independent verification of everything upstream   (the gate)
    -> human approval, bound to the exact arguments   (if policy asks for it)
    -> durable intent -> tool call -> outcome and audit event in one transaction
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
from dataclasses import dataclass
from typing import Any, Literal

from jsonschema import Draft202012Validator

from .canonical import digest, mac
from .contracts import Contract, Step, resolve_refs
from .errors import (
    ApprovalRequired, ContractInvalid, GateFailed, IndeterminateEffect, InvalidToolResponse,
    PolicyDenied, SkillFlowError, ToolError, ToolTimeout, TransientToolError,
)
from .gateway import ToolGateway
from .registry import SkillRecord, SkillRegistry
from .security import ToolRule, redact
from .store import TERMINAL, Store
from .telemetry import Telemetry
from .verifier import run_request


@dataclass
class EngineConfig:
    verify: Literal["process", "inproc", "off"] = "process"
    gate: bool = True
    max_parallel: int = 4
    backoff_s: float = 0.05
    poll_s: float = 0.1
    lease_ttl_s: float = 30.0
    verify_timeout_s: float = 60.0
    seed: int | None = None


class Engine:
    def __init__(self, store: Store, registry: SkillRegistry, gateway: ToolGateway, telemetry: Telemetry,
                 config: EngineConfig | None = None) -> None:
        self.store, self.registry, self.gateway, self.telemetry = store, registry, gateway, telemetry
        self.config = config or EngineConfig()
        self.policy = gateway.policy
        self._rng = random.Random(self.config.seed)

    # -- starting ----------------------------------------------------------------------------
    def create_run(self, skill: str, inputs: dict[str, Any], mode: str = "auto", version: str = "") -> str:
        with self.telemetry.span("skill.activate", skill=skill):
            chain = self.registry.activate(skill, version)
            rec: SkillRecord = chain[-1]
            self.registry.instructions(rec)  # re-hashes SKILL.md, so a Skill edited since loading cannot run
            if rec.contract is None:
                raise ContractInvalid(f"skill {skill!r} has no verification contract, so it cannot be executed here")
            error = next(iter(Draft202012Validator(rec.contract.inputs).iter_errors(inputs)), None)
            if error:
                raise ContractInvalid(f"invalid inputs: {error.message}")
            for tool in rec.contract.tools:
                if not self.policy.rule(tool).allow:
                    raise PolicyDenied(f"{skill} needs {tool}, which is not on the allowlist", tool=tool)
        return self.store.create_run(rec.name, str(rec.version), rec.contract.model_dump(mode="json"), inputs, mode, {
            "skill_digest": rec.digest, "dependencies": [r.key for r in chain[:-1]],
            "warnings": list(rec.warnings)})

    # -- driving a run -----------------------------------------------------------------------
    async def execute(self, run_id: str) -> dict[str, Any]:
        """Run, or resume, until the run is terminal or waits for a person."""
        run = self.store.run(run_id)
        if run["status"] in TERMINAL:
            return self.summary(run_id)
        self.store.acquire(run_id, self.config.lease_ttl_s)
        me = asyncio.current_task()
        beat = asyncio.create_task(self._heartbeat(run_id, me))
        try:
            with self.telemetry.span("run", run_id=run_id, skill=run["skill"]) as span:
                contract = Contract.model_validate(json.loads(run["contract_json"]))
                interrupted = [s for s, r in self.store.steps(run_id).items() if r["status"] == "running"]
                if interrupted:
                    self.store.event(run_id, "run.recovered", {"interrupted_steps": interrupted})
                    span.set_attribute("recovered", True)
                if self.store.run(run_id)["status"] != "running":
                    self.store.set_run(run_id, "running")
                await self._drive(run_id, contract)
                span.set_attribute("status", self.store.run(run_id)["status"])
        finally:
            beat.cancel()
            self.store.release(run_id)
        return self.summary(run_id)

    async def _heartbeat(self, run_id: str, worker: asyncio.Task[Any] | None) -> None:
        while True:
            await asyncio.sleep(self.config.lease_ttl_s / 3)
            if not self.store.renew(run_id, self.config.lease_ttl_s) and worker:
                worker.cancel()  # someone else owns the run now
                return

    async def _drive(self, run_id: str, contract: Contract) -> None:
        active: dict[asyncio.Task[None], str] = {}
        stop: SkillFlowError | None = None
        waiting: set[str] = set()
        try:
            while True:
                if self.store.run(run_id)["cancel_requested"]:
                    await self._drain(active, cancel=True)
                    self._finish_cancel(run_id)
                    return
                states = self.store.steps(run_id)
                if stop is None:
                    busy = set(active.values()) | waiting
                    for step in contract.steps:
                        if len(active) >= self.config.max_parallel:
                            break
                        ready = states[step.id]["status"] in ("pending", "running", "waiting_approval")
                        if ready and step.id not in busy and all(states[d]["status"] == "succeeded" for d in step.needs):
                            active[asyncio.create_task(self._run_step(run_id, contract, step))] = step.id
                if not active:
                    if stop is not None:
                        if await self._handle_stop(run_id, contract, stop):
                            stop = None
                            continue
                        return
                    if waiting:
                        self.store.set_run(run_id, "waiting_approval")
                        return
                    report = await self.verify(run_id)
                    if report["passed"]:
                        self._complete(run_id, report)
                        return
                    stop = GateFailed("final verification failed", report=report)
                    continue
                done, _ = await asyncio.wait(active, timeout=self.config.poll_s, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    sid = active.pop(task)
                    exc = task.exception()
                    if exc is None:
                        continue
                    if isinstance(exc, ApprovalRequired):
                        waiting.add(sid)
                    elif isinstance(exc, SkillFlowError):
                        # Siblings already in flight are allowed to finish: cancelling them could
                        # turn a known outcome into an unknown one.
                        exc.details.setdefault("step", sid)
                        stop = stop or exc
                    else:
                        raise exc
        finally:
            await self._drain(active, cancel=True)

    @staticmethod
    async def _drain(active: dict[asyncio.Task[None], str], cancel: bool) -> None:
        for task in active:
            if cancel:
                task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        active.clear()

    def _finish_cancel(self, run_id: str) -> None:
        open_effects = [e["step_id"] for e in self.store.effects(run_id) if e["state"] == "intent"]
        self.store.set_run(run_id, "cancelled", error={
            "code": "cancelled", "message": "cancelled on request", "uncertain_effects": open_effects})

    # -- failure handling --------------------------------------------------------------------
    async def _handle_stop(self, run_id: str, contract: Contract, exc: SkillFlowError) -> bool:
        """Returns True when the run may continue after a correction."""
        if isinstance(exc, IndeterminateEffect):
            self.store.set_run(run_id, "indeterminate", error=exc.to_dict())
            return False
        if isinstance(exc, GateFailed):
            report: dict[str, Any] = exc.details["report"]  # type: ignore[assignment]
            failed = [c for c in report["checks"] if c["status"] != "pass"]
            self.store.event(run_id, "verification.failed", {
                "failed": [{k: c[k] for k in ("id", "status", "detail", "covers")} for c in failed]})
            blamed = {s for c in failed for s in c["covers"]}
            fixable = bool(blamed) and all(c["correctable"] for c in failed)
        else:
            step = str(exc.details.get("step", ""))
            blamed, failed = {step}, []
            spec = contract.step(step)
            fixable = (isinstance(exc, ToolError) and spec.alternate is not None
                       and self.store.steps(run_id)[step]["generation"] == 0)
        affected = blamed.union(*(contract.descendants(s) for s in blamed)) if blamed else set()
        released = [e["step_id"] for e in self.store.effects(run_id)
                    if e["state"] == "committed" and e["step_id"] in affected]
        used = self.store.run(run_id)["corrective_used"]
        if not fixable or released or used >= contract.max_corrective:
            status = "failed_verification" if isinstance(exc, GateFailed) else "failed"
            self.store.set_run(run_id, status, error={
                "code": exc.code, "message": str(exc), "blamed_steps": sorted(blamed),
                "failed_checks": [f"{c['id']}: {c['detail']}" for c in failed],
                "effects_already_released": released})
            return False
        self.store.use_corrective(run_id)
        for sid in contract.topological():
            if sid in affected:
                self.store.step_invalidate(run_id, sid, f"corrective run after {exc.code}")
        self.store.event(run_id, "run.corrective", {"rerun": sorted(affected)})
        return True

    # -- verification ------------------------------------------------------------------------
    async def verify(self, run_id: str, scope: set[str] | None = None) -> dict[str, Any]:
        if self.config.verify == "off":  # exists only for ablation experiments
            return {"passed": True, "checks": [], "duration_ms": 0.0, "verifier_pid": None, "disabled": True}
        request = {
            "db": str(self.store.path), "key_path": str(self.store.dir / "audit.key"), "run_id": run_id,
            "scope": sorted(scope) if scope is not None else None,
            "roots": [str(r) for r in [*self.policy.read_roots, *self.policy.write_roots]]}
        phase = "final" if scope is None else "gate"
        with self.telemetry.span("verify", run_id=run_id, phase=phase) as span:
            self.gateway.faults.point("in_verify", phase)
            if self.config.verify == "inproc":
                report = run_request(request)
            else:
                report = await self._verify_process(request)
            span.set_attribute("passed", report["passed"])
        self.store.event(run_id, "verification.report", {
            "phase": phase, "passed": report["passed"], "checks": len(report["checks"]),
            "failed": [c["id"] for c in report["checks"] if c["status"] != "pass"],
            "duration_ms": report["duration_ms"], "verifier_pid": report["verifier_pid"]})
        return report

    async def _verify_process(self, request: dict[str, Any]) -> dict[str, Any]:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "skillflowiq.verifier",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            async with asyncio.timeout(self.config.verify_timeout_s):
                out, err = await proc.communicate(json.dumps(request).encode())
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if proc.returncode != 0:  # fail closed
            return {"passed": False, "duration_ms": 0.0, "verifier_pid": proc.pid, "checks": [{
                "id": "verifier_process", "kind": "structural", "status": "error", "covers": [],
                "correctable": False, "detail": err.decode(errors="replace")[-300:]}]}
        return json.loads(out)

    def _complete(self, run_id: str, report: dict[str, Any]) -> None:
        """Issue a receipt: the only way a run can become `completed`."""
        run = self.store.run(run_id)
        body = {
            "run_id": run_id, "skill": f"{run['skill']}@{run['skill_version']}",
            "contract_digest": digest(json.loads(run["contract_json"])),
            "inputs_digest": digest(json.loads(run["inputs_json"])),
            "evidence": {s: r["output_ref"] for s, r in self.store.steps(run_id).items() if r["output_ref"]},
            "checks": {c["id"]: c["status"] for c in report["checks"]},
            "verified": not report.get("disabled", False),
            "audit_head": self.store.events(run_id)[-1]["mac"]}
        body["signature"] = mac(self.store.key, digest(body))
        self.store.set_run(run_id, "completed", receipt=body)

    # -- one step ----------------------------------------------------------------------------
    async def _run_step(self, run_id: str, contract: Contract, step: Step, *,
                        args: dict[str, Any] | None = None, tool: str | None = None) -> None:
        row = self.store.steps(run_id)[step.id]
        if tool is None:
            use_alternate = row["generation"] > 0 and step.alternate is not None
            tool = step.alternate.tool if use_alternate and step.alternate else step.tool
            template = (step.alternate.args if use_alternate and step.alternate else None) or step.args
        else:
            template = step.args
        with self.telemetry.span("step", run_id=run_id, step_id=step.id, tool=tool, generation=row["generation"]) as span:
            if args is None:
                args = resolve_refs(template, json.loads(self.store.run(run_id)["inputs_json"]),
                                    self.store.outputs(run_id), run_id)
            scope, rule = set(contract.tools), self.policy.rule(tool)
            decision = self.policy.decide(tool, args, scope=scope, definition=self.gateway.definitions.get(tool))
            if not decision.allowed:
                self.store.event(run_id, "policy.decision", {
                    "tool": tool, "allowed": False, "reason": decision.reason, "args_hash": digest(args)}, step.id)
                raise PolicyDenied(decision.reason, tool=tool, step=step.id)
            approved = False
            if rule.effect == "external" and self.config.gate:
                report = await self.verify(run_id, contract.ancestors(step.id))
                if report["passed"] and self.config.verify != "off":
                    self._gate_arguments(run_id, step, template, args, report)
                if not report["passed"]:
                    raise GateFailed(f"step {step.id!r} was not released", report=report, step=step.id)
            if rule.approval:
                approved = self._check_approval(run_id, step.id, tool, args)
            self.gateway.faults.point("before_intent", tool)
            args_hash = self.store.step_start(run_id, step.id, tool, args)
            if rule.effect == "external":
                output, how, key = await self._external(run_id, step, tool, args, args_hash, rule, scope, approved)
            else:
                output = await self._retrying(run_id, step, tool, args, rule, scope, approved)
                how, key = "executed", None
            self.gateway.faults.point("after_effect", tool)
            self.store.step_succeed(run_id, step.id, output, idem_key=key, how=how)
            span.set_attribute("how", how)
            self.gateway.faults.point("after_record", tool)

    def _gate_arguments(self, run_id: str, step: Step, template: dict[str, Any], args: dict[str, Any],
                        report: dict[str, Any]) -> None:
        """An agent may choose when to act, but the content of an irreversible action comes from
        the contract and verified evidence, never from the agent's own text."""
        want = resolve_refs(template, json.loads(self.store.run(run_id)["inputs_json"]), self.store.outputs(run_id), run_id)
        if digest(want) != digest(args):
            report["passed"] = False
            report["checks"].append({
                "id": f"binding:{step.id}", "kind": "structural", "status": "fail", "covers": [step.id], "correctable": True,
                "detail": "arguments differ from what the contract derives from upstream outputs"})

    def _check_approval(self, run_id: str, step_id: str, tool: str, args: dict[str, Any]) -> bool:
        args_hash = digest(args)
        status = self.store.approval_status(run_id, step_id, args_hash)
        if status == "approved":
            return True
        if status == "rejected":
            raise PolicyDenied(f"a person rejected {tool}", tool=tool, step=step_id)
        if status is None:
            summary = f"{tool} {json.dumps(redact(args), ensure_ascii=False)[:600]}"
            self.store.request_approval(run_id, step_id, args_hash, summary)
        self.store.step_status(run_id, step_id, "waiting_approval")
        raise ApprovalRequired(f"step {step_id!r} is waiting for approval", step=step_id)

    async def _call(self, run_id: str, step: Step, tool: str, args: dict[str, Any], scope: set[str],
                    approved: bool, key: str | None = None) -> dict[str, Any]:
        output = await self.gateway.call(tool, args, run_id=run_id, step_id=step.id, scope=scope,
                                         approved=approved, idem_key=key)
        if step.output_schema:
            error = next(iter(Draft202012Validator(step.output_schema).iter_errors(output)), None)
            if error:
                raise InvalidToolResponse(f"{tool}: {error.message[:200]}", tool=tool)
        return output

    async def _backoff(self, run_id: str, step: Step, attempt: int, exc: ToolError) -> None:
        delay = self.config.backoff_s * 2 ** (attempt - 1) * (0.5 + self._rng.random())
        self.store.event(run_id, "step.retry", {"attempt": attempt, "error": exc.to_dict(), "delay_s": round(delay, 3)}, step.id)
        await asyncio.sleep(delay)

    async def _retrying(self, run_id: str, step: Step, tool: str, args: dict[str, Any], rule: ToolRule,
                        scope: set[str], approved: bool) -> dict[str, Any]:
        """Reads and local writes are naturally idempotent, so repeating them is always safe."""
        for attempt in range(1, rule.max_attempts + 1):
            try:
                return await self._call(run_id, step, tool, args, scope, approved)
            except (TransientToolError, InvalidToolResponse) as exc:
                if attempt == rule.max_attempts:
                    self.store.step_status(run_id, step.id, "failed", exc.to_dict())
                    raise
                await self._backoff(run_id, step, attempt, exc)
            except (ToolError, PolicyDenied) as exc:
                self.store.step_status(run_id, step.id, "failed", exc.to_dict())
                raise
        raise AssertionError("unreachable")

    async def _external(self, run_id: str, step: Step, tool: str, args: dict[str, Any], args_hash: str,
                        rule: ToolRule, scope: set[str], approved: bool) -> tuple[dict[str, Any], str, str]:
        """Effectively-once where the tool contract allows it; otherwise stop and say so.

        key       safe to repeat: the target de-duplicates on the same key
        readback  ask the target first, repeat only if the effect is absent
        none      an unknown outcome is reported as indeterminate and never repeated
        """
        key = digest([run_id, step.id, args_hash])
        entry = self.store.effect_intent(key, run_id, step.id, tool, args_hash)
        uncertain = not entry["is_new"]  # an earlier process got this far and then died
        self.gateway.faults.point("after_intent", tool)
        for attempt in range(1, rule.max_attempts + 1):
            if uncertain:
                if rule.idempotency == "none":
                    error = IndeterminateEffect(
                        f"cannot tell whether {tool} already ran; check the target by hand", tool=tool, step=step.id)
                    self.store.step_status(run_id, step.id, "indeterminate", error.to_dict())
                    raise error
                if rule.idempotency == "readback":
                    assert rule.readback is not None
                    probe = await self.gateway.call(
                        rule.readback.tool, {k: args[v] for k, v in rule.readback.args.items()},
                        run_id=run_id, step_id=step.id)
                    if probe.get(rule.readback.found):
                        self.store.event(run_id, "effect.adopted", {"tool": tool}, step.id)
                        return probe[rule.readback.record], "adopted", key
            try:
                return await self._call(run_id, step, tool, args, scope, approved, key), "executed", key
            except (ToolTimeout, InvalidToolResponse) as exc:
                uncertain = True
                last: ToolError = exc
            except TransientToolError as exc:  # the tool said it did nothing
                last = exc
            except (ToolError, PolicyDenied) as exc:
                self.store.step_status(run_id, step.id, "failed", exc.to_dict())
                raise
            if attempt < rule.max_attempts:
                await self._backoff(run_id, step, attempt, last)
        if uncertain:
            error = IndeterminateEffect(f"{tool} never confirmed its outcome", tool=tool, step=step.id)
            self.store.step_status(run_id, step.id, "indeterminate", error.to_dict())
            raise error
        self.store.step_status(run_id, step.id, "failed", last.to_dict())
        raise last

    # -- guided mode: an agent chooses the calls, the engine enforces and verifies -----------
    async def guided_step(self, run_id: str, step_id: str, args: dict[str, Any], tool: str | None = None) -> dict[str, Any]:
        """Run one step with the agent's own arguments. Mistakes are recorded, not silently fixed."""
        run = self.store.run(run_id)
        if run["mode"] != "guided" or run["status"] in TERMINAL:
            raise SkillFlowError(f"run {run_id} does not accept steps (mode {run['mode']}, status {run['status']})")
        contract = Contract.model_validate(json.loads(run["contract_json"]))
        step = contract.step(step_id)
        tool = tool or step.tool
        decision = self.policy.decide(tool, args, scope=set(contract.tools), definition=self.gateway.definitions.get(tool))
        if not decision.allowed:  # refuse before touching state, so a denied call cannot undo finished work
            self.store.event(run_id, "policy.decision", {
                "tool": tool, "allowed": False, "reason": decision.reason, "args_hash": digest(args)}, step_id)
            raise PolicyDenied(decision.reason, tool=tool, step=step_id)
        self.store.acquire(run_id, self.config.lease_ttl_s)
        try:
            row = self.store.steps(run_id)[step_id]
            if row["status"] in ("succeeded", "failed"):
                if any(e["step_id"] == step_id and e["state"] == "committed" for e in self.store.effects(run_id)):
                    raise SkillFlowError(f"step {step_id!r} already released its side effect and cannot be repeated")
                self.store.step_invalidate(run_id, step_id, "repeated by the agent")
            if self.store.run(run_id)["status"] != "running":
                self.store.set_run(run_id, "running")
            await self._run_step(run_id, contract, step, args=args, tool=tool)
            return self.store.outputs(run_id)[step_id]
        finally:
            self.store.release(run_id)

    async def guided_finish(self, run_id: str) -> dict[str, Any]:
        """Completion is a claim. It is accepted only if independent verification passes."""
        run = self.store.run(run_id)
        if run["mode"] != "guided" or run["status"] in TERMINAL:
            return self.summary(run_id, compact=True)
        self.store.acquire(run_id, self.config.lease_ttl_s)
        try:
            report = await self.verify(run_id)
            if report["passed"]:
                self._complete(run_id, report)
            return {**self.summary(run_id, compact=True), "report": report}
        finally:
            self.store.release(run_id)

    # -- reporting ---------------------------------------------------------------------------
    def summary(self, run_id: str, *, compact: bool = False) -> dict[str, Any]:
        """`compact` shortens the receipt for a model's context; the full one stays in the database."""
        run = self.store.run(run_id)
        receipt = json.loads(run["receipt_json"]) if run["receipt_json"] else None
        if receipt and compact:
            receipt = {"verified": receipt["verified"], "checks_passed": len(receipt["checks"]), "signature": receipt["signature"]}
        return {
            "run_id": run_id, "skill": run["skill"], "status": run["status"],
            "steps": {s: r["status"] for s, r in self.store.steps(run_id).items()},
            "error": json.loads(run["error_json"]) if run["error_json"] else None,
            "receipt": receipt,
            "pending_approvals": [
                {k: a[k] for k in ("step_id", "args_hash", "summary")} for a in self.store.pending_approvals(run_id)]}
