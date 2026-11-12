"""HTTP health and Telegram webhook endpoints for the Render bot service."""

import os
import json
import hashlib
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bot
from telebot import types, util


WEBHOOK_PATH = "/telegram-webhook"
WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "").strip() or hashlib.sha256(
    (bot.BOT_TOKEN + ":telegram-webhook").encode("utf-8")
).hexdigest()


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

    def do_POST(self):
        if self.path != WEBHOOK_PATH:
            self.send_error(404)
            return
        supplied_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not secrets.compare_digest(supplied_secret, WEBHOOK_SECRET):
            self.send_error(403)
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0 or content_length > 20 * 1024 * 1024:
                self.send_error(400)
                return
            update_data = json.loads(self.rfile.read(content_length))
            update = types.Update.de_json(update_data)
            bot.clear_previous_private_reply(update)
            bot.bot.process_new_updates([update])
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            print(f"Invalid Telegram webhook update: {exc}", flush=True)
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format_string, *args):
        return


port = int(os.getenv("PORT", "10000"))
server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
public_url = (
    os.getenv("RENDER_EXTERNAL_URL", "").strip()
    or os.getenv("PUBLIC_URL", "").strip()
    or os.getenv("WEBHOOK_URL", "").strip()
).rstrip("/")
if not public_url:
    raise RuntimeError(
        "Missing webhook public URL. Set RENDER_EXTERNAL_URL, PUBLIC_URL, or WEBHOOK_URL "
        "in your hosting environment (e.g. Render, Railway, Fly.io, VPS)."
    )
webhook_url = f"{public_url}{WEBHOOK_PATH}"
if not bot.bot.set_webhook(
    url=webhook_url,
    secret_token=WEBHOOK_SECRET,
    allowed_updates=util.update_types,
):
    raise RuntimeError(f"Telegram rejected webhook setup for {webhook_url}; check the bot token and public URL")
print(f"Telegram webhook configured at {webhook_url}", flush=True)
try:
    bot.configure_command_menus()
    print("Private and group command menus configured", flush=True)
except Exception as exc:
    print(f"Could not configure Telegram command menus: {exc}", flush=True)
print(f"Health endpoint listening on 0.0.0.0:{port}", flush=True)
server.serve_forever()
