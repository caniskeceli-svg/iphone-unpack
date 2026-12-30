"""The web page. Standard library only."""

import base64
import hmac
import ipaddress
import json
import os
import secrets
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files as package_files
from urllib.parse import parse_qs, urlsplit

from . import Problem, usb

MAX_BODY = 64 * 1024
LOCAL_ENDINGS = (".localhost", ".local", ".lan", ".home", ".internal", ".home.arpa")


def host_of(value):
    try:
        return (urlsplit("//" + value).hostname or "").rstrip(".")
    except ValueError:
        return ""


def host_allowed(value, extra=()):
    """Blocks DNS rebinding: a strange website cannot make its own name point at this page and read it.
    Addresses, plain names and home-network names are fine; other names must be listed in IPHONE_UNPACK_HOSTS."""
    host = host_of(value or "")
    if not host:
        return False
    try:
        ipaddress.ip_address(host.split("%")[0])
        return True
    except ValueError:
        return "." not in host or host.endswith(LOCAL_ENDINGS) or host in extra


class Handler(BaseHTTPRequestHandler):
    server_version, sys_version = "iphone-unpack", ""
    timeout = 60

    def log_message(self, *_):
        pass  # no request log: nothing private can end up in it

    def reply(self, status, body, kind="application/json", headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        """Host, cross-site and optional page password checks. Replies itself when the answer is no."""
        srv = self.server
        if not host_allowed(self.headers.get("Host"), srv.hosts):
            name = host_of(self.headers.get("Host") or "")[:200]
            self.reply(403, {"error": f'The name "{name}" is not allowed here. Add it to the setting IPHONE_UNPACK_HOSTS and restart, '
                                      "or open this page by the server's IP address."})
            return False
        if srv.page_password:
            given = self.headers.get("Authorization", "")
            try:
                password = base64.b64decode(given.removeprefix("Basic "), validate=True).partition(b":")[2]
            except ValueError:
                password = b""
            if not hmac.compare_digest(password, srv.page_password.encode()):
                self.close_connection = True
                self.reply(401, {"error": "Password needed."}, headers=[("WWW-Authenticate", 'Basic realm="iPhone Unpack"')])
                return False
        return True

    def same_site(self):
        origin = self.headers.get("Origin")
        if origin:
            names = {host_of(self.headers.get("Host", "")), host_of(self.headers.get("X-Forwarded-Host", ""))}
            if origin == "null" or urlsplit(origin).hostname not in names - {""}:
                return False
        if self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
            return False
        return hmac.compare_digest(self.headers.get("X-Token", "").encode(), self.server.token.encode())

    def do_GET(self):
        if urlsplit(self.path).path == "/health":
            return self.reply(200, {"ok": True})
        if not self.allowed():
            return
        url, app = urlsplit(self.path), self.server.app
        if url.path == "/":
            nonce = secrets.token_urlsafe(16)
            page = self.server.page.replace("{{NONCE}}", nonce).replace("{{TOKEN}}", self.server.token)
            policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'self'; "
                      "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.reply(200, page.encode(), "text/html; charset=utf-8", [("Content-Security-Policy", policy)])
        elif url.path == "/icon.png":
            self.reply(200, self.server.icon, "image/png")
        elif url.path == "/api/state":
            self.reply(200, app.state())
        elif url.path == "/api/job":
            self.reply(200, app.job.view() if app.job else {})
        elif url.path == "/api/folders":
            self.reply(200, app.folders(parse_qs(url.query).get("for", ["output"])[0]))
        else:
            self.reply(404, {"error": "Not found."})

    def do_POST(self):
        self.close_connection = True  # an unread body must not be taken for the next request
        if not self.allowed():
            return
        if not self.same_site():
            return self.reply(403, {"error": "This request did not come from this page. Reload the page."})
        try:
            size = int(self.headers.get("Content-Length", ""))
            if self.headers.get_content_type() != "application/json" or not 0 <= size <= MAX_BODY:
                raise ValueError
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError
        except (ValueError, RecursionError):
            return self.reply(400, {"error": "Bad request."})
        action = ACTIONS.get(self.path)
        if not action:
            return self.reply(404, {"error": "Not found."})
        try:
            self.reply(200, action(self.server.app, body))
        except Problem as problem:
            self.reply(409, {"error": str(problem)})
        except Exception as error:
            print(f"Unexpected error in {self.path}: {type(error).__name__}", flush=True)
            self.reply(500, {"error": f"Unexpected error ({type(error).__name__})."})


def _password(body):
    password = body.get("password") or ""
    if not isinstance(password, str) or len(password) > 1000:
        raise Problem("The password is not valid.")
    return password


def _device(app, body):
    found = app.backup(body.get("backup"))
    return found["device"], found["name"]


def _cancel(app, _body):
    if app.job:
        app.job.cancel()
    return {}


ACTIONS = {
    "/api/check-setup": lambda app, b: app.settings.check_setup(b)[1],
    "/api/setup": lambda app, b: app.settings.save_setup(b),
    "/api/check-device": lambda app, b: app.settings.check_device(b)[1],
    "/api/device": lambda app, b: app.settings.save_device(*_device(app, b), b),
    "/api/phones": lambda app, b: app.phones(),
    "/api/pair": lambda app, b: {"message": usb.pair(b.get("device"))},
    "/api/backup": lambda app, b: app.start("Backup", app.make_backup(
        b.get("device"), b.get("full") is True, b.get("update_existing") is True, b.get("copy_first") is True)).view(),
    "/api/preview": lambda app, b: app.start("Preview", app.preview(b.get("backup"), _password(b))).view(),
    "/api/unpack": lambda app, b: app.start("Unpack", app.unpack(b.get("backup"), _password(b))).view(),
    "/api/copy": lambda app, b: app.start("Second copy", app.copy(b.get("backup"))).view(),
    "/api/cancel": _cancel,
}


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows would otherwise let two programs share one port.
    allow_reuse_address = os.name != "nt"

    def __init__(self, app, address, port, hosts=(), page_password=""):
        self.app, self.token, self.page_password = app, secrets.token_urlsafe(32), page_password
        self.hosts = {h.strip().lower() for h in hosts if h.strip()}
        here = package_files(__package__)
        self.page = here.joinpath("page.html").read_text(encoding="utf-8")
        self.icon = here.joinpath("icon.png").read_bytes()
        super().__init__((address, port), Handler)

    def handle_error(self, request, client_address):
        pass  # a browser that hung up; the default would print a traceback


def serve(app, address, port, hosts=(), page_password=""):
    server = Server(app, address, port, hosts, page_password)

    def stop(*_):
        if app.job and app.job.state == "running":
            app.job.cancel()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    print(f"iPhone Unpack is open at http://{address}:{server.server_port}", flush=True)
    server.serve_forever()
    server.server_close()
