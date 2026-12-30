# Verify before the side effect

*What happened when I moved verification in front of the irreversible step*

An agent that gets a number wrong is a nuisance. An agent that gets it wrong, publishes it and reports success is an incident. The usual answer is a check at the end of the workflow. By then the record is out.

SkillFlowIQ is a small open-source engine that tests a different order: check first, act second.

## The setup

MCP gives agents tools. Agent Skills give them procedures. Neither says whether the procedure was followed or whether the result is right. A `SKILL.md` can say "the group sums must add up to the total", but nothing makes that true.

So I added a sidecar file. It lists the steps, what each one needs, and checks that code can evaluate. The standard Skill stays untouched. Before any step with an external effect, a separate process opens the run's evidence read-only, recomputes the numbers from the source file with exact fractions, and compares. If a check fails, the step is not released. The check names the steps it covers, so only those run again.

One detail turned out to matter: the arguments of the final action must also be derivable from verified evidence. Without that rule, an agent could do everything right and still publish something else.

## What the experiment says

I wrote a scripted agent that skips steps, miscopies values, picks the wrong operation and sometimes obeys text planted in the data. Every architecture got the same agent and the same seeded mistakes. No language model was involved and the mistake rates are my assumptions, so the absolute numbers mean little. The differences are the result.

| 100 jobs, medium mistake rate | Wrong record published | Wrong but reported as done |
| --- | --- | --- |
| Tool search plus a Skill | 29 | 39 |
| Same, plus a stable idempotency key | 29 | 31 |
| SkillFlowIQ, checks only at the end | 30 | 5 |
| SkillFlowIQ, checks before the effect | 6 | 6 |

Checking at the end makes failures honest. It does not make them harmless. The third row has the same checks as the fourth and publishes five times as many wrong records.

The six that remain are the most instructive part. In each one the agent did flawless work on the wrong input file. No verifier can know what you meant.

## Crashes

I killed the process with `SIGKILL` at five points, including the worst one: after the effect, before the outcome was saved. If the tool accepts an idempotency key or offers a lookup, all 50 runs recovered without a duplicate. If it offers neither, the engine stops and says the outcome is unknown. That is the correct answer. "Exactly once" belongs to the tool's contract, and an engine cannot add it from outside.

A plain script with a stable key avoided duplicates just as well. If duplicates are your only problem, use a key.

## Where it loses

**It is slow.** Six fast tool calls take 20 ms on their own and 309 ms here, mostly because each verification starts a new Python process. In-process verification brings that to 63 ms. Beside a model call this may not matter. In a tight loop it will.

**It rejects some good work.** Harmless rounding and a source file that grew later both failed my checks. A contract is only as good as the person who wrote it.

**Keyword search is not enough for tool discovery.** Direct queries found the right tool every time. Paraphrases found it in the top five about one time in five.

**Context is not the reason to use it.** Dynamic discovery cut 247 KB of definitions to about 5 KB. That saving is available without my engine, and Claude Code already does it by default.

## Building it found bugs in it

The attack list showed that my policy resolved relative write paths against a different directory from the tool, so a "reports only" rule allowed overwriting the source data. The tampering tests showed that a record with the wrong content passed. The ablation metric at first hid exactly the effect I was looking for, because it judged the repaired file and not the published record. Each was found by judging the target system and not the engine's own account of itself. That is the same principle the engine is built on.

## What is not known yet

How a real model behaves in these setups. The harness is in the repository, and it runs on a normal Claude plan. Until it has been run with enough repetitions, treat this as evidence about architectures and not about models.

If you take one thing from this: list the steps in your workflow that cannot be undone, and look at what has to be true before each one runs. If the answer is "the agent said so", that is where to start.

*Related work, sources and all raw data are in the repository: [prior art](PRIOR_ART.md), [results](RESULTS.md), [limits](TRADEOFFS.md).*
