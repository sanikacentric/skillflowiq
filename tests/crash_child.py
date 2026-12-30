"""Executes a run and dies by SIGKILL at a named point. Used by the crash tests and benchmark."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from helpers import service  # noqa: E402

from skillflowiq.faults import Fault  # noqa: E402


async def main() -> None:
    home, run_id, tool, point = sys.argv[1:5]
    svc = service(Path(home), Fault(tool, point))
    svc.gateway.faults.real_kill = True
    async with svc:
        await svc.engine.execute(run_id)


asyncio.run(main())
