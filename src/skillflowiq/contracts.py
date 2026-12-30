"""SkillFlowIQ verification contracts.

NOT part of the Agent Skills standard. A contract is an optional sidecar file,
`skillflow.contract.yaml`, next to an unmodified SKILL.md. Any Agent Skills host that does not
know about SkillFlowIQ simply ignores it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .errors import ContractInvalid

CONTRACT_FILE = "skillflow.contract.yaml"

CHECK_KINDS = (
    "csv_aggregate", "csv_stats", "file_digest", "artifact_contains",
    "repo_line_count", "expr", "sqlite_effect_count",
)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Requirement(_Strict):
    skill: str
    version: str = ">=0"


class Alternate(_Strict):
    """A different tool for the same step, used on a corrective attempt."""

    tool: str
    args: dict[str, Any] | None = None


class Step(_Strict):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]{0,40}$")
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    needs: list[str] = Field(default_factory=list)
    mandatory: bool = True
    output_schema: dict[str, Any] | None = None
    alternate: Alternate | None = None


class Check(_Strict):
    id: str
    kind: Literal[CHECK_KINDS]  # type: ignore[valid-type]
    covers: list[str] = Field(min_length=1, description="Steps to blame and re-run when this check fails")
    params: dict[str, Any] = Field(default_factory=dict)


class Contract(_Strict):
    apiVersion: Literal["skillflowiq/v1"]
    skill: str
    version: str
    requires: list[Requirement] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    tools: list[str] = Field(min_length=1, description="Upper bound on tools; policy can only narrow it")
    forbids: list[str] = Field(default_factory=list, description="Tools that must not be used alongside this Skill")
    inputs: dict[str, Any] = Field(default_factory=lambda: {"type": "object"})
    steps: list[Step] = Field(min_length=1)
    checks: list[Check] = Field(default_factory=list)
    max_corrective: int = Field(default=1, ge=0, le=5)

    @model_validator(mode="after")
    def _consistent(self) -> "Contract":
        ids = [s.id for s in self.steps]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate step ids")
        known = set(ids)
        for step in self.steps:
            for ref in set(step.needs) | step_refs(step.args):
                if ref not in known:
                    raise ValueError(f"step {step.id!r} refers to unknown step {ref!r}")
            missing = step_refs(step.args) - self.ancestors(step.id)
            if missing:
                raise ValueError(f"step {step.id!r} uses output of {sorted(missing)} without needing it")
            for tool in filter(None, [step.tool, step.alternate.tool if step.alternate else None]):
                if tool not in self.tools:
                    raise ValueError(f"step {step.id!r} uses undeclared tool {tool!r}")
            if step.output_schema:
                Draft202012Validator.check_schema(step.output_schema)
        for check in self.checks:
            if not set(check.covers) <= known:
                raise ValueError(f"check {check.id!r} covers unknown steps")
        Draft202012Validator.check_schema(self.inputs)
        self.topological()
        return self

    def step(self, step_id: str) -> Step:
        for s in self.steps:
            if s.id == step_id:
                return s
        raise ContractInvalid(f"unknown step {step_id!r}")

    def ancestors(self, step_id: str) -> set[str]:
        by_id = {s.id: s for s in self.steps}
        out: set[str] = set()
        stack = list(by_id[step_id].needs)
        while stack:
            cur = stack.pop()
            if cur not in out and cur in by_id:
                out.add(cur)
                stack.extend(by_id[cur].needs)
        return out

    def descendants(self, step_id: str) -> set[str]:
        return {s.id for s in self.steps if step_id in self.ancestors(s.id)}

    def topological(self) -> list[str]:
        done: list[str] = []
        left = {s.id: set(s.needs) for s in self.steps}
        while left:
            ready = [sid for sid, needs in left.items() if needs <= set(done)]
            if not ready:
                raise ValueError(f"dependency cycle among {sorted(left)}")
            for sid in ready:
                done.append(sid)
                del left[sid]
        return done


def step_refs(value: Any) -> set[str]:
    """Step ids referenced as `$steps.<id>.output...` anywhere in an argument template."""
    if isinstance(value, str) and value.startswith("$steps."):
        return {value.split(".")[1]}
    if isinstance(value, dict):
        return set().union(*(step_refs(v) for v in value.values())) if value else set()
    if isinstance(value, list):
        return set().union(*(step_refs(v) for v in value)) if value else set()
    return set()


def resolve_refs(value: Any, inputs: dict[str, Any], outputs: dict[str, Any], run_id: str = "") -> Any:
    """Fill in a template. A reference must be the whole string: there is no interpolation, so
    tool output can never be spliced into another argument's text."""
    if isinstance(value, str) and value.startswith("$"):
        if value == "$run.id":
            return run_id
        parts = value[1:].split(".")
        if parts[0] == "inputs":
            cur: Any = inputs
            path = parts[1:]
        elif parts[0] == "steps" and len(parts) >= 3 and parts[2] == "output":
            if parts[1] not in outputs:
                raise ContractInvalid(f"output of step {parts[1]!r} is not available")
            cur, path = outputs[parts[1]], parts[3:]
        else:
            raise ContractInvalid(f"bad reference {value!r}")
        for key in path:
            try:
                cur = cur[int(key)] if isinstance(cur, list) else cur[key]
            except (KeyError, IndexError, ValueError, TypeError) as exc:
                raise ContractInvalid(f"reference {value!r} does not resolve") from exc
        return cur
    if isinstance(value, dict):
        return {k: resolve_refs(v, inputs, outputs, run_id) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_refs(v, inputs, outputs, run_id) for v in value]
    return value


def parse_contract(text: str) -> Contract:
    try:
        data = yaml.safe_load(text)
        return Contract.model_validate(data)
    except (yaml.YAMLError, ValidationError, SchemaError, ValueError) as exc:
        raise ContractInvalid(f"invalid contract: {exc}") from exc


def load_contract(path: Path) -> Contract:
    return parse_contract(path.read_text(encoding="utf-8"))
