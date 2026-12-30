# Using SkillFlowIQ with Claude Code

## Set up

```bash
. .venv/bin/activate
cp -r examples/claude-code my-project && cd my-project
skillflowiq init --home skillflowiq-home
claude
```

Claude Code finds `.mcp.json`, asks once whether to trust the server, and loads the `verified-run` Skill from `.claude/skills`. The `skillflowiq` command must be on your `PATH`; otherwise put its full path in `.mcp.json`. Check with `/mcp`.

Then try:

* *"Make a verified metrics report from data/sales.csv: amount by region, into reports/sales.md, channel finance."*
* *"Run a repository health report on sample_repo and submit it to the review channel."* This one stops for your approval.

## Approvals

`repo-health-report` needs a person. With Claude Code 2.1.304 or later the run is an MCP Task, and the request is sent as a standard elicitation, which Claude Code shows as a dialog. Otherwise approve in a second terminal:

```bash
skillflowiq approve --home skillflowiq-home <run-id>
```

It asks you to type `approve`, needs a real terminal and has no flag to skip the question. The example settings also deny that command to Claude. An agent with unrestricted shell access under your user account could still get around this, so keep shell access restricted when approvals matter.

## What has been confirmed

| Check | Result |
| --- | --- |
| Claude Code 2.1.358 starts the server and registers its 9 tools | Confirmed: [evidence](evidence/claude-code-connection.json). No model was called |
| MCP Tasks, elicitation, cancel and resume after a restart | Confirmed with the official Python SDK client in `tests/test_tasks_and_server.py`. **Not yet confirmed in Claude Code itself** |
| Claude completing jobs through SkillFlowIQ | **Not run yet.** It needs your sign-in |

## Run the live evaluation

This needs you because it uses your Claude plan. It runs `claude -p` in three setups (plain MCP, MCP plus a Skill, SkillFlowIQ) and judges each by the published record and the file.

```bash
claude                                    # once: /login with your Max plan, then /exit
python live/claude_eval.py --dry-run      # calls no model
python live/claude_eval.py --runs 3       # 9 short sessions
python dashboard/build.py                 # puts the results on the dashboard
```

**Cost.** Signed in with a Claude plan, `claude -p` [counts against your normal plan limits](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan). The script stops if an API key or a cloud-provider variable is set. It cannot see whether extra usage is switched on in your account, so switch that off first if you want a hard stop at the limit.

Three runs per setup show whether the integration works. They are too few for claims about accuracy. Raw event streams stay in `results/claude_live_raw/`, which Git ignores. Read them before you share them.
