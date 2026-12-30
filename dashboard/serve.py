"""Live mode: `python dashboard/serve.py` serves the page on localhost and runs scenarios on demand.

Only the fixed scenario names can be run. Requests need a per-start token and a localhost Host
header, so another website open in the browser cannot trigger anything.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from build import load, render  # noqa: E402
from scenarios import SCENARIOS, record  # noqa: E402

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
TOKEN = secrets.token_urlsafe(24)


class Handler(BaseHTTPRequestHandler):
    page = b""

    def reply(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def local(self) -> bool:
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def do_GET(self) -> None:
        if self.local() and self.path == "/":
            self.reply(200, self.page, "text/html; charset=utf-8")
        else:
            self.reply(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        key = self.path.removeprefix("/run/")
        if not self.local() or not secrets.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            self.reply(403, b"forbidden", "text/plain")
        elif key not in SCENARIOS:
            self.reply(404, b"unknown scenario", "text/plain")
        else:
            self.reply(200, json.dumps(asyncio.run(record(key))).encode(), "application/json")

    def log_message(self, *_: object) -> None:
        pass


if __name__ == "__main__":
    print("Recording the scenarios once...", flush=True)
    Handler.page = render(load(), TOKEN).encode()
    print(f"Open http://127.0.0.1:{PORT}  (Ctrl+C to stop)", flush=True)
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
