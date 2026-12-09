"""Serves the release dashboard on the host and port in dashboard.toml."""

import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
CONFIG = tomllib.loads((HERE / "dashboard.toml").read_text())
PAGE = (HERE / "index.html").read_bytes()


class Dashboard(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(PAGE)))
        self.end_headers()
        self.wfile.write(PAGE)


if __name__ == "__main__":
    server = ThreadingHTTPServer((CONFIG["host"], CONFIG["port"]), Dashboard)
    print(f"Serving the release dashboard on http://{CONFIG['host']}:{CONFIG['port']}/", flush=True)
    server.serve_forever()
