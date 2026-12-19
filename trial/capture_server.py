"""A local stand-in for POST /api/navlogs, so the extension can capture a week of
browsing for the trial without the AWS backend.

    python capture_server.py                       listens on 127.0.0.1:3000, writes navlogs.jsonl
    python capture_server.py --port 3001 --out week1.jsonl

It accepts whatever the extension posts (it ignores the SigV4 signature) and appends
each navlog as one JSON line, adding the id and created_at that add_navlog adds. Only
content navlogs are kept by default; navigation events add nothing to the trial.
Screenshots are dropped.
"""

from __future__ import annotations

import argparse
import json
import threading
import uuid
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_BODY_BYTES = 5 * 1024 * 1024


def make_handler(out_path: str, keep_all: bool, lock: threading.Lock):
    class Handler(BaseHTTPRequestHandler):
        def _cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            # Echo the requested headers: a "*" wildcard never covers Authorization,
            # which Amplify's signed requests send.
            requested = self.headers.get("Access-Control-Request-Headers")
            self.send_header(
                "Access-Control-Allow-Headers",
                requested or "Authorization, Content-Type, X-Amz-Date, X-Amz-Security-Token, X-Amz-User-Agent",
            )

        def do_OPTIONS(self) -> None:  # noqa: N802 (http.server naming)
            self.send_response(204)
            self._cors()
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") not in ("/api/navlogs", "/prod/api/navlogs"):
                self.send_response(404)
                self._cors()
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_BODY_BYTES:
                self.send_response(400)
                self._cors()
                self.end_headers()
                return
            try:
                navlog = json.loads(self.rfile.read(length))
                if not isinstance(navlog, dict):
                    raise ValueError("not an object")
            except ValueError:
                self.send_response(400)
                self._cors()
                self.end_headers()
                return
            kept = keep_all or navlog.get("type") == "content"
            if kept:
                navlog.pop("image", None)
                navlog.pop("body_inner_html", None)
                navlog.setdefault("id", uuid.uuid4().hex)
                navlog.setdefault("created_at", datetime.now(UTC).isoformat())
                with lock, open(out_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(navlog, ensure_ascii=False) + "\n")
            self.send_response(201)
            self._cors()
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"stored": kept}).encode())

        def log_message(self, fmt: str, *args) -> None:
            pass

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=3000)
    parser.add_argument("--out", default="navlogs.jsonl")
    parser.add_argument("--keep-all", action="store_true", help="also keep navigation navlogs")
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.out, args.keep_all, threading.Lock()))
    print(f"Capturing navlogs on http://{args.host}:{args.port}/api/navlogs into {args.out}")
    server.serve_forever()


if __name__ == "__main__":
    main()
