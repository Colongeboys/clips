#!/usr/bin/env python3
"""Serve the clips folder. A link with ?dl=1 downloads the file."""
import os
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "clips")


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=ROOT, **kwargs)

    def do_GET(self):
        q = parse_qs(urlparse(self.path).query)
        self.download = "dl" in q
        super().do_GET()

    def end_headers(self):
        if getattr(self, "download", False):
            name = os.path.basename(urlparse(self.path).path)
            if name.lower().endswith((".mp4", ".zip")):
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
        super().end_headers()

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", 3000), Handler)
    srv.daemon_threads = True
    srv.serve_forever()
