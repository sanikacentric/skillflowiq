"""Agent Skill registry: standard SKILL.md parsing plus versioning, integrity, dependencies, conflicts."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .canonical import digest, digest_bytes
from .contracts import CONTRACT_FILE, Contract, parse_contract
from .discovery import Hit, SearchIndex
from .errors import ContractInvalid, DependencyError, SkillConflict, SkillIntegrityError, SkillInvalid
from .security import scan_untrusted

_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FIELDS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
MAX_FILES, MAX_BYTES = 512, 16 * 1024 * 1024  # limits from the MCP Skills extension


@dataclass(frozen=True)
class SkillRecord:
    name: str
    description: str
    version: Version
    root: Path
    frontmatter: dict[str, Any]
    manifest: dict[str, str]  # relative path -> sha256
    contract: Contract | None
    warnings: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        return digest(self.manifest)

    @property
    def key(self) -> str:
        return f"{self.name}@{self.version}"

    def metadata(self) -> dict[str, str]:
        """Progressive disclosure level 1: all that is shown before a Skill is activated."""
        return {"name": self.name, "description": self.description}


@dataclass
class ScanReport:
    loaded: list[str] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)


def parse_skill_md(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        raise SkillInvalid("SKILL.md must start with YAML frontmatter")
    head, sep, body = text[4:].partition("\n---")
    if not sep:
        raise SkillInvalid("SKILL.md frontmatter is not closed")
    try:
        meta = yaml.safe_load(head)
    except yaml.YAMLError as exc:
        raise SkillInvalid(f"SKILL.md frontmatter is not valid YAML: {exc}") from exc
    if not isinstance(meta, dict):
        raise SkillInvalid("SKILL.md frontmatter must be a mapping")
    return meta, body.lstrip("-").lstrip("\n")


def validate_frontmatter(meta: dict[str, Any], dirname: str) -> list[str]:
    """Agent Skills specification rules. Returns warnings; raises SkillInvalid on violations."""
    name, desc = meta.get("name"), meta.get("description")
    if not isinstance(name, str) or not _NAME.match(name) or len(name) > 64:
        raise SkillInvalid(f"invalid skill name {name!r}")
    if name != dirname:
        raise SkillInvalid(f"skill name {name!r} must match its directory {dirname!r}")
    if not isinstance(desc, str) or not desc.strip() or len(desc) > 1024:
        raise SkillInvalid("description must be 1-1024 characters")
    compat = meta.get("compatibility")
    if compat is not None and (not isinstance(compat, str) or not 1 <= len(compat) <= 500):
        raise SkillInvalid("compatibility must be 1-500 characters")
    extra = meta.get("metadata") or {}
    if not isinstance(extra, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in extra.items()):
        raise SkillInvalid("metadata must map strings to strings")
    return [f"non-standard frontmatter field {k!r}" for k in meta if k not in _FIELDS]


def build_manifest(root: Path) -> tuple[dict[str, str], dict[str, bytes]]:
    files: dict[str, bytes] = {}
    total = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise SkillInvalid(f"symlink not allowed in a skill: {path.name}")
        if path.is_file():
            data = path.read_bytes()
            total += len(data)
            files[path.relative_to(root).as_posix()] = data
            if len(files) > MAX_FILES or total > MAX_BYTES:
                raise SkillInvalid("skill exceeds 512 files or 16 MiB")
    return {k: digest_bytes(v) for k, v in files.items()}, files


class SkillRegistry:
    """Loads Skills from one or more roots.

    When a lock file is given, only Skills whose complete file manifest matches the lock are
    usable: unknown, changed, added or removed files all fail closed.
    """

    def __init__(self, roots: Sequence[Path | str], lock_path: Path | str | None = None) -> None:
        self.roots = [Path(r) for r in roots]
        self.lock_path = Path(lock_path) if lock_path else None
        self.skills: dict[str, SkillRecord] = {}
        self.report = ScanReport()
        self.scan()

    # -- loading -----------------------------------------------------------------------------
    def scan(self) -> ScanReport:
        self.skills, self.report = {}, ScanReport()
        lock = self._read_lock()
        for root in self.roots:
            for folder in sorted(p for p in root.iterdir() if (p / "SKILL.md").is_file()) if root.is_dir() else []:
                label = f"{root.name}/{folder.name}"
                try:
                    rec = self._load(folder)
                    if lock is not None:
                        self._check_lock(rec, lock)
                    if rec.key in self.skills:
                        raise SkillInvalid(f"{rec.key} is already provided by {self.skills[rec.key].root}")
                    self.skills[rec.key] = rec
                    self.report.loaded.append(rec.key)
                except (SkillInvalid, SkillIntegrityError, ContractInvalid, UnicodeDecodeError) as exc:
                    self.report.rejected[label] = str(exc)
        latest = [self.resolve(n) for n in sorted({r.name for r in self.skills.values()})]
        self.index = SearchIndex((r.name, {"name": (r.name, 2.0), "description": (r.description, 1.0)}) for r in latest)
        return self.report

    def _load(self, folder: Path) -> SkillRecord:
        manifest, files = build_manifest(folder)
        text = files["SKILL.md"].decode("utf-8")
        meta, body = parse_skill_md(text)
        warnings = validate_frontmatter(meta, folder.name)
        warnings += [f"suspicious instruction: {f}" for f in scan_untrusted(body)]
        raw = str((meta.get("metadata") or {}).get("version", "0.0.0"))
        try:
            version = Version(raw)
        except InvalidVersion as exc:
            raise SkillInvalid(f"metadata.version {raw!r} is not a version") from exc
        contract = None
        if CONTRACT_FILE in files:
            contract = parse_contract(files[CONTRACT_FILE].decode("utf-8"))
            if contract.skill != meta["name"] or Version(contract.version) != version:
                raise ContractInvalid("contract skill/version does not match SKILL.md")
        return SkillRecord(meta["name"], meta["description"], version, folder, meta, manifest, contract, tuple(warnings))

    # -- integrity ---------------------------------------------------------------------------
    def _read_lock(self) -> dict[str, dict[str, str]] | None:
        if self.lock_path is None:
            return None
        try:
            return json.loads(self.lock_path.read_text())["skills"]
        except (OSError, ValueError, KeyError) as exc:
            raise SkillIntegrityError(f"cannot read lock file {self.lock_path}: {exc}") from exc

    @staticmethod
    def _check_lock(rec: SkillRecord, lock: dict[str, dict[str, str]]) -> None:
        want = lock.get(rec.key)
        if want is None:
            raise SkillIntegrityError(f"{rec.key} is not in the lock file")
        if want != rec.manifest:
            diff = sorted(k for k in set(want) | set(rec.manifest) if want.get(k) != rec.manifest.get(k))
            raise SkillIntegrityError(f"{rec.key} differs from the lock file: {', '.join(diff)}")

    def write_lock(self, path: Path | str) -> None:
        body = {"version": 1, "skills": {k: r.manifest for k, r in sorted(self.skills.items())}}
        Path(path).write_text(json.dumps(body, indent=2) + "\n")

    # -- use ---------------------------------------------------------------------------------
    def resolve(self, name: str, spec: str = "") -> SkillRecord:
        try:
            wanted = SpecifierSet(spec, prereleases=True)
        except InvalidSpecifier as exc:
            raise DependencyError(f"bad version range {spec!r}") from exc
        found = [r for r in self.skills.values() if r.name == name and r.version in wanted]
        if not found:
            raise DependencyError(f"no usable skill {name!r} matching {spec or 'any version'!r}")
        return max(found, key=lambda r: r.version)

    def search(self, query: str, k: int = 3) -> list[Hit]:
        return self.index.search(query, k) or self.index.fuzzy(query, k)

    def instructions(self, rec: SkillRecord) -> str:
        """Level 2: the SKILL.md body, re-hashed at read time so a later edit is caught."""
        return parse_skill_md(self.read_file(rec, "SKILL.md"))[1]

    def read_file(self, rec: SkillRecord, rel: str) -> str:
        """Level 3: a bundled file. Only manifest entries can be read, which rules out traversal."""
        if rel not in rec.manifest:
            raise SkillIntegrityError(f"{rel!r} is not part of {rec.key}")
        data = (rec.root / rel).read_bytes()
        if digest_bytes(data) != rec.manifest[rel]:
            raise SkillIntegrityError(f"{rel!r} changed after {rec.key} was loaded")
        return data.decode("utf-8")

    def activate(self, name: str, spec: str = "") -> list[SkillRecord]:
        """Resolve a Skill with its dependencies, dependencies first, and reject conflicts."""
        order: list[SkillRecord] = []
        visiting: list[str] = []

        def visit(n: str, s: str) -> None:
            if n in visiting:
                raise DependencyError(f"skill dependency cycle: {' -> '.join([*visiting, n])}")
            rec = self.resolve(n, s)
            chosen = next((r for r in order if r.name == n), None)
            if chosen:
                if chosen.version not in SpecifierSet(s, prereleases=True):
                    raise SkillConflict(f"{n} {chosen.version} was chosen but {s!r} is also required")
                return
            visiting.append(n)
            for req in rec.contract.requires if rec.contract else []:
                visit(req.skill, req.version)
            visiting.pop()
            order.append(rec)

        visit(name, spec)
        self.check_conflicts(order)
        return order

    @staticmethod
    def check_conflicts(records: Sequence[SkillRecord]) -> None:
        for a in records:
            for b in records:
                if a is b or a.contract is None:
                    continue
                if b.name in a.contract.conflicts:
                    raise SkillConflict(f"{a.name} declares a conflict with {b.name}")
                clash = set(a.contract.forbids) & set(b.contract.tools if b.contract else [])
                if clash:
                    raise SkillConflict(f"{a.name} forbids {sorted(clash)}, which {b.name} requires")
