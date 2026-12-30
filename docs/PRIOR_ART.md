# Prior art

Research date: 30 December 2026. This was a focused search, not a systematic review. For the papers I read abstracts or search excerpts, not full texts, so check a paper before you rely on what is said about it here.

## The platform

| Topic | State | Source |
| --- | --- | --- |
| MCP | Introduced November 2024 | [Announcement](https://www.anthropic.com/news/model-context-protocol) |
| Current specification | 2026-07-28: stateless requests, capabilities declared per request, optional extensions | [Specification](https://modelcontextprotocol.io/specification/latest) |
| MCP Tasks | Moved from the core into the official extension `io.modelcontextprotocol/tasks` | [Overview](https://modelcontextprotocol.io/extensions/tasks/overview), [specification](https://github.com/modelcontextprotocol/ext-tasks) |
| Tasks in the Python SDK | Not implemented. The [roadmap](https://github.com/modelcontextprotocol/python-sdk/blob/main/ROADMAP.md) says so, and I confirmed it in the installed 2.4.1 package. FastMCP 4 is [reported](https://mcpstepbystep.com/learn/tasks-and-extensions/) to support it | |
| Skills over MCP | Official extension with SHA-256 manifests. Marked provisional in the Python SDK | [Overview](https://modelcontextprotocol.io/extensions/skills/overview) |
| Agent Skills | `name` and `description` required. `allowed-tools` is experimental. The specification defines no versioning, dependencies, integrity or verification | [Specification](https://agentskills.io/specification), [background](https://www.anthropic.com/research/equipping-agents-for-the-real-world-with-agent-skills) |
| On-demand tool loading | Described by Anthropic, including one workflow that went from about 150,000 tokens to 2,000 | [Code execution with MCP](https://www.anthropic.com/research/code-execution-with-mcp) |
| Claude Code | Tool search is on by default. MCP Tasks need version 2.1.304 or later | [MCP docs](https://code.claude.com/docs/en/mcp) |

The [Decoding Tech article](https://decodingtechstore.pages.dev/blog/mcp-is-evolving-skills-tasks-and-ai-agents/) gives a readable overview of Skills, Tasks and elicitation. It cites no sources, so nothing here rests on it alone.

## Who already does what

| Work | What it covers | What I did not find in it |
| --- | --- | --- |
| [VIGIL](https://arxiv.org/abs/2606.26524) | Runtime enforcement of rules taken from Skills, over tool-call traces, using SMT | Recomputing results, reading the target, crash recovery |
| [SkillPact](https://github.com/kajisho5/skillpact) | Signed, machine-readable Skill contracts checked before install | Runtime enforcement (out of scope by its own statement) |
| [SKILL.nb](https://arxiv.org/abs/2606.08049) | Skills as notebooks with validation gates and repair | A ledger for external effects |
| [Contractual Skills](https://arxiv.org/abs/2605.22634) | A structure for writing contracts in Markdown | Enforcement |
| [Verified Tool Calls](https://arxiv.org/abs/2608.02645) | Checking external state after an uncertain call before retrying | Skill contracts |
| [Idempotency Is Not Recovery](https://arxiv.org/abs/2611.23353) | Authorization, action ledger, reconciliation and evidence, tested with injected faults and a target-side oracle | A check of whether the content was right |
| [AgentFaultBench](https://arxiv.org/abs/2611.20711), [Where Does Exactly-Once Live?](https://arxiv.org/abs/2609.29095) | Benchmarks for fault recovery and duplicate effects | They are benchmarks |
| Temporal, Restate, DBOS | Mature durable execution | Anything about Skills or the correctness of results |
| [skills-mcp](https://github.com/Jignesh-Ponamwar/skills-mcp) | Searchable Skill registry over MCP | Verification |

## What is different here

No single part is new. Contracts, runtime enforcement, ledgers and readback all exist, and *Idempotency Is Not Recovery* is close to the recovery half of this project.

The part I did not find elsewhere is how they are **connected**:

1. independent recomputation from source data is the condition for releasing an irreversible step;
2. the arguments of that step must be derivable from the contract and verified evidence;
3. a failed check decides which steps run again;
4. MCP Tasks and the Skill format stay standard on the outside.

The ablation isolates point 1. With the same agent and the same mistakes, 30 of 100 jobs published a wrong record when verification ran only at the end, and 6 did with the gate ([results](RESULTS.md)). Read this as "I did not find it in a focused search", not as a claim to be first.
