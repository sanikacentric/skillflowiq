# Demonstration walkthrough (about 5 minutes)

```bash
. .venv/bin/activate
python dashboard/serve.py          # then open http://127.0.0.1:8765
```

Without the server, open `docs/index.html`. It shows the same scenarios as recordings.

1. **The point.** In *Watch a run*, choose *Tool returns a wrong total* and press **Play**. The gate reports `total_correct`, only four of the six steps run again, and one record is published.
2. **Why the gate matters.** Choose *Same fault, checks only at the end*. The error is still found, but "Records at the target" is already 1.
3. **A real crash.** Choose *Process killed after publishing* and press **Run it now**. A child process really dies by `SIGKILL`. Look for `run.lease_takeover`, then a single record.
4. **An honest limit.** Choose *Killed, and the tool offers no way to check*. The run ends as unknown.
5. **An agent that makes things up.** Choose *Agent skips a step and invents numbers*. Publishing is refused, and so is the claim to be finished.
6. **The comparison.** In *What reaches the user*, change how often the agent slips. Start with *Never*, where SkillFlowIQ brings no benefit.

The same in a terminal:

```bash
skillflowiq init --home demo
skillflowiq run --home demo repo-health-report --inputs '{"path":"sample_repo","report":"reports/r.md","channel":"review"}'
skillflowiq approve --home demo <run-id>     # type: approve
skillflowiq resume --home demo <run-id>
skillflowiq events --home demo <run-id>
echo "tampered" >> demo/workspace/reports/r.md
skillflowiq verify --home demo <run-id>      # now fails: report_intact
```
