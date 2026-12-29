import http.client
import json
import os
import select
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROUTES = json.loads(os.environ["ROUTES"])
DEFAULT = int(os.environ["DEFAULT_PORT"])
PORTS = sorted({DEFAULT, *ROUTES.values()})
LISTEN = int(os.environ.get("LISTEN_PORT", "11434"))
LOADING = ("/api/chat", "/api/generate", "/api/embed", "/api/embeddings", "/v1/chat/completions", "/v1/completions", "/v1/embeddings", "/v1/responses", "/v1/messages")
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-connection"}
CHUNK = 1 << 16
SWAP_POLL = 0.5
gate = threading.Condition()
inflight = {port: 0 for port in PORTS}


def call(port, method, path, body=None, headers=None, timeout=30):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def loaded(port):
    status, body = call(port, "GET", "/api/ps")
    return [model["name"] for model in json.loads(body).get("models") or []] if status == 200 else []


def port_for(model):
    if not model:
        return DEFAULT
    name = model if ":" in model else f"{model}:latest"
    return ROUTES.get(name, DEFAULT)


def claim(port):
    others = [other for other in PORTS if other != port]
    with gate:
        gate.wait_for(lambda: not any(inflight[other] for other in others))
        if not inflight[port]:
            for other in others:
                for name in loaded(other):
                    body = json.dumps({"model": name, "keep_alive": 0}).encode()
                    call(other, "POST", "/api/generate", body, {"Content-Type": "application/json"}, timeout=None)
            while any(loaded(other) for other in others):
                time.sleep(SWAP_POLL)
        inflight[port] += 1


def release(port):
    with gate:
        inflight[port] -= 1
        gate.notify_all()


def watch_client_disconnect(client_sock, upstream, done):
    while not done.is_set():
        try:
            readable, _, _ = select.select([client_sock], [], [], 0.25)
        except (OSError, ValueError):
            return
        if not readable or done.is_set():
            continue
        try:
            peek = client_sock.recv(1, socket.MSG_PEEK)
        except OSError:
            peek = b""
        if peek == b"":
            sock = upstream.sock
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    sock.close()
                except OSError:
                    pass
            try:
                upstream.close()
            except OSError:
                pass
            return


class Router(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def body(self):
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            data = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0], 16)
                if not size:
                    self.rfile.readline()
                    return bytes(data)
                data += self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def reply(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def merged_ps(self):
        models = []
        for port in PORTS:
            status, body = call(port, "GET", "/api/ps")
            if status == 200:
                models += json.loads(body).get("models") or []
        self.reply(200, {"models": models})

    def version(self):
        versions = [call(port, "GET", "/api/version") for port in PORTS]
        bad = [status for status, _ in versions if status != 200]
        if bad:
            self.reply(503, {"error": "an ollama instance is not ready"})
            return
        self.reply(200, json.loads(versions[0][1]))

    def handle_any(self):
        path = self.path.split("?", 1)[0]
        try:
            if self.command == "GET" and path == "/api/ps":
                return self.merged_ps()
            if self.command == "GET" and path == "/api/version":
                return self.version()
        except (OSError, http.client.HTTPException, ValueError):
            return self.reply(503, {"error": "an ollama instance is unavailable"})
        data = self.body()
        model = None
        if data[:1] in (b"{", b"["):
            try:
                parsed = json.loads(data)
                if isinstance(parsed, dict):
                    model = parsed.get("model") or parsed.get("name")
            except ValueError:
                model = None
        port = port_for(model)
        claimed = self.command == "POST" and path in LOADING
        if claimed:
            claim(port)
        headers = {key: value for key, value in self.headers.items() if key.lower() not in HOP | {"content-length", "host"}}
        if data:
            headers["Content-Length"] = str(len(data))
        upstream = http.client.HTTPConnection("127.0.0.1", port, timeout=None)
        response = None
        done = threading.Event()
        if claimed:
            watcher = threading.Thread(
                target=watch_client_disconnect,
                args=(self.connection, upstream, done),
                daemon=True,
            )
            watcher.start()
        try:
            upstream.request(self.command, self.path, data or None, headers)
            response = upstream.getresponse()
            length = response.getheader("Content-Length")
            try:
                self.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in HOP:
                        self.send_header(key, value)
                if self.command == "HEAD" or response.status in (204, 304):
                    self.end_headers()
                    return
                if length is None:
                    self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
            except OSError:
                self.close_connection = True
                return
            while chunk := response.read1(CHUNK):
                try:
                    if length is not None:
                        self.wfile.write(chunk)
                    else:
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                except OSError:
                    self.close_connection = True
                    return
            if length is None:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    self.close_connection = True
        except (OSError, http.client.HTTPException):
            self.close_connection = True
        finally:
            done.set()
            upstream.close()
            if claimed:
                release(port)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_PATCH = handle_any

    def do_OPTIONS(self):
        self.handle_any()


def terminate(signum, frame):
    sys.exit(128 + signum)


signal.signal(signal.SIGTERM, terminate)
server = ThreadingHTTPServer(("0.0.0.0", LISTEN), Router)
server.daemon_threads = True
server.serve_forever()
