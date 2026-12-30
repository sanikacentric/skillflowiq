# Trade-offs, negative findings and limits

## Negative findings

* **No mistakes, no benefit.** With a flawless agent all setups are 100% correct, and SkillFlowIQ is only slower.
* **A stable idempotency key is enough against duplicates.** Restart plus key matched the ledger in every kill test. The ledger adds resuming without repeating finished work, support for tools that only have a lookup, and an honest "unknown".
* **Keyword search fails on paraphrases.** The right tool was in the top five for 100% of direct queries and only 21–26% of paraphrased ones. The ranker was not tuned after this was measured. An agent that rewrites its query in the tools' vocabulary may do better; that is untested.
* **Verification rejects some good results.** A tool that rounds to six decimals, or a source file that legitimately grew after the run, both fail. Both are fixable with a tolerance or a snapshot, which the author of the contract has to think of.
* **Verification does not know what you meant.** All silent errors left in the simulation come from correct work on the wrong file.
* **At 17 tools, a Skill plus search uses more context than loading everything** (5.6 KB against 4.9 KB).

Defects that the benchmarks found in this project, since fixed: relative write paths were checked against the wrong base directory, which allowed overwriting source data; a record with the wrong content was accepted; a denied call undid finished work; damaged evidence could not be repaired; an early version of the ablation metric hid wrong records.

## Design trade-offs

| Decision | Gain | Price |
| --- | --- | --- |
| Verifier in its own process | Separate memory, fails closed if it crashes | Most of the 309 ms. In-process mode takes 63 ms |
| Verify before each effect and again at the end | Wrong records stay in | Two verifications for one effect |
| Hand-written contracts | Checks are exact and explain themselves | Work for every Skill. A weak contract gives weak protection |
| Fixed plan from the contract | Injected text cannot change the plan | No open-ended tasks. Guided mode is freer but still follows the declared steps |
| SQLite on one machine | Nothing to run | No distributed workers |
| fsync on every commit | Survives power loss | About 9 ms per run |
| BM25 without embeddings | No model, no download, deterministic | Weak on paraphrases |
| Own Tasks implementation | Works today with the official SDK | To be replaced once the SDK ships one |

## Known limits

* **No accuracy result with a real model.** The architecture comparison uses a scripted agent with assumed mistake rates. Most of its mistake types are ones the contract was built to catch, so the size of the improvement is not a forecast.
* The author wrote the queries, attacks and changes. They show behaviour, not real-world frequencies.
* The audit chain uses a key that the same user account can read. It detects accidents and simple tampering, not an attacker with your permissions.
* Whoever approves a malicious contract into the lock file gives it everything the policy allows.
* Sensitive text that does not look like a credential is not masked.
* The path check and the tool's own file access are separate moments, so another process swapping a symlink in between could win a race.
* `sqlite_effect_count` reads the demo outbox. Other targets need their own check kind in `verifier.py`.
* A tool server that ignores cancellation keeps working after a timeout.
* Tested on Linux with Python 3.13. macOS should work, except that process start times are read from `/proc`, so a recycled process id could delay a takeover by up to 30 seconds. Windows is untested.

## Future work

1. Run the live evaluation with enough repetitions to compare setups.
2. Check plugins, so that effects at HTTP services and other databases can be verified too.
3. Test query rewriting and small local embeddings against the paraphrase set, with fresh queries.
4. Snapshot source files, so that later changes do not fail an old run.
5. Draft contracts from a Skill's text, and measure how often the draft misses a check.
6. Sign receipts with an asymmetric key held outside the user's account.
7. Test Tasks against the official conformance tools once they cover the extension.
