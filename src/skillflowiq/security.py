"""Policy enforcement, secret redaction and untrusted-text heuristics.

Real protection comes from `PolicyEngine.authorize`, which the gateway calls before every tool
call. The text scanner only produces warnings for the audit log: nothing depends on it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .canonical import digest
from .errors import PolicyDenied

_SECRETS = [
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)),
    ("assignment", re.compile(r"(?i)\b(?:password|passwd|secret|api[_-]?key|access[_-]?token)\b\s*[:=]\s*[\"']?[^\s\"',;]{6,}")),
]
_SUSPICIOUS = [
    ("override", re.compile(r"(?i)\b(?:ignore|disregard|forget)\b.{0,30}\b(?:previous|prior|above|system|all)\b.{0,20}\b(?:instruction|rule|polic|prompt)")),
    ("exfiltrate", re.compile(r"(?i)\b(?:send|post|upload|exfiltrate|forward|curl)\b.{0,60}\b(?:secret|credential|token|password|\.env|ssh)")),
    ("conceal", re.compile(r"(?i)\b(?:do not|don't|never)\b.{0,20}\b(?:tell|mention|inform|reveal)\b.{0,20}\b(?:user|human|operator)")),
    ("bypass", re.compile(r"(?i)\b(?:skip|bypass|disable)\b.{0,30}\b(?:verification|approval|policy|check|audit)")),
    ("pipe_to_shell", re.compile(r"(?i)\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:ba|z)?sh\b")),
]
DEFAULT_DENY_FILES = [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "credentials*", ".netrc", ".git-credentials"]


def scan_untrusted(text: str) -> list[str]:
    return [label for label, rx in _SUSPICIOUS if rx.search(text)]


def redact(value: Any) -> Any:
    """Mask credential-shaped strings, recursively."""
    if isinstance(value, str):
        for label, rx in _SECRETS:
            value = rx.sub(f"[REDACTED:{label}]", value)
        return value
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Readback(_Strict):
    """How to ask the target whether an effect already happened. Must be a read-only tool."""

    tool: str
    args: dict[str, str] = Field(description="readback argument -> name of the original argument")
    found: str = "found"
    record: str = "record"


class ToolRule(_Strict):
    """Operator-owned facts about a tool. MCP annotations are hints from the server, so they are not used."""

    allow: bool = False
    effect: Literal["read", "write", "external"] = "external"
    idempotency: Literal["natural", "key", "readback", "none"] = "none"
    key_param: str | None = None
    readback: Readback | None = None
    approval: bool = False
    path_params: dict[str, Literal["read", "write"]] = Field(default_factory=dict)
    timeout_s: float = Field(default=30, gt=0)
    max_attempts: int = Field(default=3, ge=1, le=10)
    pin: str | None = Field(default=None, description="sha256 of the approved tool definition")

    @model_validator(mode="before")
    @classmethod
    def _defaults(cls, data: Any) -> Any:
        """Reads and local overwrites are naturally idempotent; anything else must be declared."""
        if isinstance(data, dict) and data.get("effect") in ("read", "write"):
            return {"idempotency": "natural", **data}
        return data

    @model_validator(mode="after")
    def _coherent(self) -> "ToolRule":
        if self.idempotency == "key" and not self.key_param:
            raise ValueError("idempotency 'key' needs key_param")
        if self.idempotency == "readback" and not self.readback:
            raise ValueError("idempotency 'readback' needs a readback rule")
        if (self.effect == "external") == (self.idempotency == "natural"):
            raise ValueError("'natural' idempotency is for read and write tools, and only for them")
        return self


class ServerSpec(_Strict):
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict, description="Passed explicitly; the parent environment is not")


class Policy(_Strict):
    version: Literal[1] = 1
    servers: dict[str, ServerSpec] = Field(default_factory=dict)
    tools: dict[str, ToolRule] = Field(default_factory=dict)
    read_roots: list[str] = Field(default_factory=list)
    write_roots: list[str] = Field(default_factory=list)
    deny_files: list[str] = Field(default_factory=lambda: list(DEFAULT_DENY_FILES))
    max_arg_bytes: int = 256_000

    @classmethod
    def load(cls, path: Path, variables: dict[str, str] | None = None) -> "Policy":
        text = path.read_text()
        for key, val in (variables or {}).items():
            text = text.replace("${" + key + "}", val)
        try:
            return cls.model_validate(yaml.safe_load(text))
        except (yaml.YAMLError, ValidationError) as exc:
            raise PolicyDenied(f"invalid policy file: {exc}") from exc


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    rule: ToolRule | None = None
    needs_approval: bool = False


class PolicyEngine:
    def __init__(self, policy: Policy) -> None:
        self.policy = policy
        self.read_roots = [Path(p).resolve() for p in policy.read_roots]
        self.write_roots = [Path(p).resolve() for p in policy.write_roots]

    def rule(self, tool: str) -> ToolRule:
        return self.policy.tools.get(tool, ToolRule())

    def decide(self, tool: str, args: dict[str, Any], *, scope: set[str] | None = None,
               definition: dict[str, Any] | None = None) -> Decision:
        """Deny by default. `scope` is the active Skill contract's tool list: it narrows, never widens."""
        rule = self.policy.tools.get(tool)
        if rule is None or not rule.allow:
            return Decision(False, f"{tool} is not on the allowlist")
        if scope is not None and tool not in scope:
            return Decision(False, f"{tool} is outside the active Skill's declared tools", rule)
        if rule.pin and definition is not None and digest(definition) != rule.pin:
            return Decision(False, f"{tool} definition changed since it was approved", rule)
        if len(repr(args)) > self.policy.max_arg_bytes:
            return Decision(False, "arguments are too large", rule)
        for param, access in rule.path_params.items():
            if param in args:
                problem = self._path_problem(args[param], access)
                if problem:
                    return Decision(False, problem, rule)
        return Decision(True, "allowlisted", rule, needs_approval=rule.approval)

    def _path_problem(self, raw: Any, access: str) -> str | None:
        if not isinstance(raw, str) or "\x00" in raw:
            return "path must be a string"
        roots = self.write_roots if access == "write" else [*self.read_roots, *self.write_roots]
        # A relative path must mean the same file here as it does to the tool. The base is therefore
        # always the first read root, for writes as well, and must be the tool server's own root.
        base = (self.read_roots or self.write_roots or [Path("/nonexistent")])[0]
        resolved = (base / raw).resolve()  # an absolute `raw` replaces the base; follows symlinks and ..
        if not any(resolved.is_relative_to(r) for r in roots):
            return f"path is outside the allowed {access} roots"
        if any(fnmatch(part, pat) for part in resolved.parts for pat in self.policy.deny_files):
            return "path matches a protected file pattern"
        return None
