# Architecture

## The idea

Most agent stacks verify at the end, if they verify at all. That is too late for a step that cannot be undone. SkillFlowIQ makes verification a **precondition of the side effect**:

1. A step with an external effect is released only after an independent verifier has passed everything upstream of it.
2. The content of that step comes from the contract and verified evidence. An agent can choose when to act, not what gets published.
3. A failed check names the steps it covers. Only those and their dependents run again, and at most `max_corrective` times.
4. `completed` is a verdict. A run reaches it only with a receipt, and an agent's claim to be finished is just a request for verification.

## Components

```mermaid
flowchart TB
  U[User or agent] --> S[MCP server: 9 tools + Skills and Tasks extensions]
  S --> R[Skill registry<br/>lock file, versions, conflicts]
  S --> T[Tool index<br/>BM25, trigram fallback, budget]
  S --> E[Engine<br/>DAG, retries, lease, recovery]
  E -->|every call| G[Gateway + policy<br/>deny by default]
  G --> D1[(Downstream MCP servers)]
  E --> DB[(SQLite<br/>state, ledger, evidence, audit chain)]
  E -->|before each effect and at the end| V[Verifier process<br/>read-only, no project imports]
  V -. reads .-> DB
  V -. recomputes from .-> F[(Source files)]
  V -. counts records in .-> X[(Target system)]
```

The verifier is separate on purpose. It has its own reference resolution and arithmetic (exact fractions, while the tools use floats), opens the database read-only, and reads the target directly. A test fails if it ever imports project code. No language model takes part in any verdict.

## A step with an external effect

```mermaid
sequenceDiagram
  participant E as Engine
  participant V as Verifier
  participant H as Person
  participant L as Ledger
  participant T as Tool
  E->>V: verify all upstream steps
  alt a check fails
    V-->>E: failed checks and the steps they cover
    E->>E: invalidate those steps and dependents, run again
  else all pass
    E->>E: compare arguments with contract + evidence
    opt policy asks for approval
      E->>H: approve exactly these arguments?
      H-->>E: approved (bound to the argument hash)
    end
    E->>L: commit intent
    E->>T: call with idempotency key
    T-->>E: result
    E->>L: outcome + audit event, one transaction
  end
```

## Recovery

A run has a lease that names the host, process id and process start time, so a new process can take over from a dead one at once and never from a live one.

| Tool offers | Outcome unknown after a crash or timeout |
| --- | --- |
| Reads and local overwrites | Run again |
| Idempotency key | Call again with the same key |
| Lookup (`readback`) | Ask the target. Adopt the result if it is there, otherwise call |
| Neither | Stop as `indeterminate`. Never repeated, never reported as done |

**This is not exactly-once execution.** With a key or a lookup the effect is applied once as far as the target honours its own contract. `readback` still has a gap if the target is eventually consistent. An error whose text contains `transient:` is taken as "nothing happened"; that is a convention between tool and operator, not part of MCP.

```mermaid
stateDiagram-v2
  [*] --> pending
  pending --> running
  running --> waiting_approval
  waiting_approval --> running
  running --> running: correction or recovery
  running --> completed: final verification passed
  running --> failed_verification
  running --> failed
  running --> indeterminate
  running --> cancelled
```

## MCP Tasks mapping

Specification: `io.modelcontextprotocol/tasks`, revision 2026-07-28.

| Engine | Task |
| --- | --- |
| pending, running | `working` |
| waiting_approval | `input_required` with a standard `elicitation/create` request |
| completed | `completed` |
| failed, failed_verification, indeterminate | `completed` with `isError: true`, because the specification reserves `failed` for JSON-RPC errors |
| cancelled | `cancelled` |

A client that does not declare the extension gets an ordinary result. After a server restart, the next `tasks/get` resumes the run. `notifications/tasks` is optional in the specification and is not implemented.

## The contract file

`skillflow.contract.yaml` sits next to an unmodified `SKILL.md`. It declares inputs (JSON Schema), a tool list, steps with dependencies, optional alternate tools, and checks.

```yaml
- id: total
  tool: workbench/csv_total
  args: {path: $inputs.path, column: $inputs.value}
  alternate: {tool: workbench/csv_total_streaming}   # used on a corrective run
checks:
- id: total_correct
  kind: csv_aggregate          # recomputed by the verifier from the source file
  covers: [total]              # what to blame, and run again
  params: {path: $inputs.path, column: $inputs.value, op: sum, expect: $steps.total.output.total}
```

A reference must be the whole value. There is no text interpolation, so tool output cannot be spliced into another argument. Always-on checks: audit chain, mandatory steps, evidence digests, output schemas, order, argument provenance and authorization. Declared kinds: `csv_aggregate`, `csv_stats`, `file_digest`, `artifact_contains`, `repo_line_count`, `expr`, `sqlite_effect_count`.

## Security model

Skills, tool descriptions, tool output and documents are untrusted. The operator's `policy.yaml` and the lock file are trusted.

* Every call goes through `ToolGateway.call`, which authorizes and logs before it connects.
* Anything not listed is denied. A Skill's tool list can narrow access and never widen it.
* Tool annotations are ignored for decisions, because the server under suspicion writes them.
* Paths are resolved through symlinks and `..`, and must fall under the allowed roots.
* Skills must match the lock file in full. Files are hashed again when read.
* Tool definitions can be pinned (`skillflowiq pins`), so a changed description is refused.
* Credential-shaped strings are masked before output is stored or returned.
* Pattern matching for injection only writes warnings. Nothing depends on it.

## Observability

OpenTelemetry spans (`run`, `step`, `tool.call`, `verify`, `skill.activate`, `discover.*`) go to `.state/traces.jsonl`. Pass any other `SpanExporter` to `Telemetry` to send them elsewhere. The audit chain in SQLite is separate: it is the evidence, while traces are for debugging.
