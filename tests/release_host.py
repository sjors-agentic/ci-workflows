"""A local stand-in for a release host and the `curl` shim that points a step's https download at it.

Shared by test_pinned_downloads.py (the steps' retry flags against a flaky host) and test_fetch_pinned.py
(scripts/fetch-pinned.sh against a host that answers once).
"""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Self

# Per request to one path: "504", "reset" (a connection closed without a reply) or "ok"; the last entry repeats.
FLAKY = ("504", "reset", "504", "ok")

# Runs the real curl with the step's own flags, except that it drops `--proto =https --tlsv1.2` (the local
# server speaks plain HTTP), sets `--retry-delay` to 1 (curl backs off exponentially from 1 s when it is 0), and
# sends every https URL to the local host. It appends curl's exit status to $CURL_LOG.
CURL_SHIM = """#!/bin/bash
args=()
while [ $# -gt 0 ]; do
  case "$1" in
    --proto) shift ;;
    --tlsv1.2) ;;
    --retry-delay) args+=("$1" 1); shift ;;
    https://*) args+=("$FLAKY_BASE/${1##*/}") ;;
    *) args+=("$1") ;;
  esac
  shift
done
"$REAL_CURL" "${args[@]}"
rc=$?
echo "$rc" >> "$CURL_LOG"
exit "$rc"
"""
UNAME_SHIM = '#!/bin/bash\n[ "${1:-}" = -m ] && echo x86_64 || exec /usr/bin/uname "$@"\n'


class ReleaseHost:
    """Serves `body` to every path, with the first requests to a path answered by `script`. Use as a context
    manager; `base` is its URL and `hits` the request count per path."""

    def __init__(self, body: bytes = b"not the pinned release", script: tuple[str, ...] = FLAKY):
        self.hits: dict[str, int] = {}
        hits, outer = self.hits, self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                n = hits[self.path] = hits.get(self.path, 0) + 1
                step = outer.script[min(n, len(outer.script)) - 1]
                if step == "reset":
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                self.send_response(504 if step == "504" else 200)
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                self.wfile.write(outer.body)

            def log_message(self, format, *args):
                pass

        self.body, self.script = body, script
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self) -> Self:
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return self

    def __exit__(self, *_exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def write_shims(bin_dir: Path) -> None:
    for name, text in {"curl": CURL_SHIM, "uname": UNAME_SHIM}.items():
        (bin_dir / name).write_text(text)
        (bin_dir / name).chmod(0o755)
