"""HTTP health endpoint for running the polling bot as a Render Web Service."""

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import bot


class HealthHandler(BaseHTTPRequestHandler):
    def _respond(self, include_body):
        if self.path not in ("/", "/health"):
            self.send_error(404)
            return
        body = b"caption bot is running\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def do_GET(self):
        self._respond(include_body=True)

    def do_HEAD(self):
        self._respond(include_body=False)

    def log_message(self, format_string, *args):
        return


port = int(os.getenv("PORT", "10000"))
server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
poller = Thread(target=bot.run_polling, name="telegram-poller", daemon=True)
poller.start()
print(f"Health endpoint listening on 0.0.0.0:{port}", flush=True)
server.serve_forever()
