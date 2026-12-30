"""Run every track: `python -m benchmarks`. Results go to results/*.json and *.csv."""

import time

from benchmarks import agent_sim, crash_bench, discovery_bench, overhead_bench, report, security_bench, verifier_bench

if __name__ == "__main__":
    for module in (discovery_bench, crash_bench, verifier_bench, security_bench, overhead_bench, agent_sim, report):
        start = time.time()
        module.main()
        print(f"{module.__name__:<32} {time.time() - start:6.1f}s", flush=True)
