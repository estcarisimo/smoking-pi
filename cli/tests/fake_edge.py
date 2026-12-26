"""What a public name can answer, for cli/tests/tunnel.bats: local HTTPS
servers on ports the system picks.

    fake_edge.py CERT KEY PORTS_FILE REQUESTS_LOG

PORTS_FILE gets "NAME PORT" lines once every server listens:
  access   Cloudflare Access in front of the name, for the team `example`
  other    the same, for another team
  grafana  a Grafana with no login in front of it
  nothing  Cloudflare, for a name whose tunnel has no connector
  partial  Access in front of all but Grafana's dashboards
  lead     a fleet lead's port
"""

import http.server
import os
import ssl
import sys
import threading


def login(team, path):
    return 302, f"https://{team}.cloudflareaccess.com/cdn-cgi/access/login/grafana.example.com?redirect_url={path}"


def grafana(path):
    if path == "/api/health":
        return 200, None
    return 302, "/login"


ANSWERS = {
    "access": lambda path: login("example", path),
    "other": lambda path: login("somebody-else", path),
    "grafana": grafana,
    "nothing": lambda path: (530, None),
    "partial": lambda path: grafana(path) if path.startswith("/d/") else login("example", path),
    "lead": lambda path: (200 if path == "/fleet/root" else 404, None),
}


def server(name, context, log):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            print(name, self.path, "cookie" if self.headers["Cookie"] else "-", file=log, flush=True)
            status, location = ANSWERS[name](self.path)
            body = b'{"database": "ok"}' if status == 200 else b""
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    made = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    made.socket = context.wrap_socket(made.socket, server_side=True)
    return made


def main():
    cert, key, ports_file, requests_log = sys.argv[1:]
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    log = open(requests_log, "a", encoding="utf-8")
    servers = {name: server(name, context, log) for name in ANSWERS}
    for each in servers.values():
        threading.Thread(target=each.serve_forever, daemon=True).start()
    with open(ports_file + ".new", "w", encoding="utf-8") as ports:
        ports.writelines(f"{name} {each.server_port}\n" for name, each in servers.items())
    os.rename(ports_file + ".new", ports_file)
    threading.Event().wait()


main()
