# SkillFlowIQ

**An execution engine for MCP tools and Agent Skills that checks the work before the side effect.**

An agent can skip a step, copy a number wrongly or trust a bad tool answer, then publish the result and say it is done. SkillFlowIQ puts independent verification in front of every irreversible step. Separate code recomputes the results from the source data. If a check fails, nothing is released and only the affected steps run again.

```
request → find Skill → find tools → policy → plan from the contract → run steps durably
                                                                          │
                        published ← save intent ← human approval ← VERIFICATION GATE
                            │
                        final verification → signed receipt → "completed"
```

[Results dashboard](docs/index.html) · [Results](docs/RESULTS.md) · [Design](docs/ARCHITECTURE.md) · [Prior art](docs/PRIOR_ART.md) · [Claude Code setup](docs/CLAUDE_CODE.md) · [Demo](docs/DEMO.md) · [Trade-offs and limits](docs/TRADEOFFS.md)

## What was measured

| Question | Result | Evidence |
| --- | --- | --- |
| Does gating beat checking at the end? | 6 of 100 jobs published a wrong record with the gate, 30 without it | Synthetic agent, no model |
| Does it survive a kill at the worst moment? | 50 of 50 kills recovered with no duplicate when the tool offers a key or a lookup. With neither, it reports "unknown" and does not guess | Real `SIGKILL` |
| Does the verifier miss things? | 0 of 320 changes inside the contract's reach, 60 of 380 counting errors that no contract covers | Labelled changes to real runs |
| Does it reject good work? | Yes: 40 of 120 acceptable results, all from two causes (harmless rounding, source file grown later) | Same |
| Context at 500 tools | 247 KB with everything loaded, 5.4 KB with tool search, 4.8 KB here | Measured bytes, synthetic catalog |
| What does it cost? | About 15 times the latency of plain calls by default (309 ms against 20 ms for six fast tools), 3 times with the in-process verifier | One 2-core machine |

**When a simpler setup is better.** If the agent makes no mistakes, SkillFlowIQ is only slower. If duplicates are your only problem, a stable idempotency key fixes that on its own. Almost all of the context saving comes from dynamic discovery, which Claude Code already does by default.

**Not measured yet:** accuracy with a real model. The harness for that is ready ([Claude Code setup](docs/CLAUDE_CODE.md)).

## Install

Needs Python 3.11 or later on Linux or macOS. No API key, account or cloud service.

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
python -m pytest
```

## Try it

```bash
skillflowiq init --home skillflowiq-home
skillflowiq run --home skillflowiq-home csv-metrics-report --inputs '{
  "path": "data/sales.csv", "value": "amount", "group": "region",
  "report": "reports/sales.md", "channel": "finance"}'

python dashboard/serve.py        # dashboard with a "Run it now" button, localhost only
```

## Use it from Claude Code

```bash
claude mcp add skillflowiq -- "$(which skillflowiq)" serve --home "$PWD/skillflowiq-home"
```

Then ask: *"Use SkillFlowIQ to make a verified metrics report from data/sales.csv."* See [docs/CLAUDE_CODE.md](docs/CLAUDE_CODE.md).

## What is standard and what is not

| Piece | Status |
| --- | --- |
| MCP tools, stdio, cancellation, elicitation | Official MCP, through the official Python SDK 2.4.1 |
| Serving Skills over MCP | Official extension `io.modelcontextprotocol/skills`, SDK implementation |
| MCP Tasks | Official extension `io.modelcontextprotocol/tasks`. The Python SDK does not ship it, so `tasks_ext.py` implements the published specification through the SDK's extension API |
| `SKILL.md` | Agent Skills standard, unmodified |
| `skillflow.contract.yaml` | **SkillFlowIQ only.** An optional file next to `SKILL.md`. Other hosts ignore it |
| Checkpoints, retries, effect ledger, gate, receipts | **SkillFlowIQ only.** MCP provides none of these |
| `.mcp.json`, permission rules, `claude -p` | Claude Code only |

## Repository

```
src/skillflowiq/   engine (about 2,900 lines) and the demo tool server
  registry.py        Skills: validation, versions, lock file, dependencies, conflicts
  contracts.py       verification contract format
  discovery.py       tool and Skill search        context.py   context budget
  security.py        policy, paths, redaction      gateway.py   the only path to a tool
  store.py           SQLite state, ledger, audit chain
  runtime.py         execution, recovery, gate, correction
  verifier.py        independent verifier (imports nothing from the project)
  tasks_ext.py       MCP Tasks extension           server.py    MCP server
  template/          demo Skills, policy and data copied by `skillflowiq init`
tests/             unit, adversarial, crash and protocol tests; test_scenarios.py has the 18 scenarios
benchmarks/        six tracks: `python -m benchmarks` (about 5 minutes)
results/           raw JSON and CSV
dashboard/         page template, recorder and live server
live/              real Claude Code evaluation, for your own plan
examples/          Claude Code project
docs/              design, results, article; index.html works on GitHub Pages
```

## Acknowledgments

Built with AI-assisted development (Claude). The tests and benchmarks in this repository were executed, and the reported numbers are generated from their output.

Apache-2.0. See [LICENSE](LICENSE).
