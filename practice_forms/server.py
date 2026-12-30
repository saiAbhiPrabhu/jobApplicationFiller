"""Practice-form test server: serves practice_forms/<letter>/ and records submissions."""
import json
import re
import threading
import time
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".json": "application/json"}


class State:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.submissions = []


class Handler(BaseHTTPRequestHandler):
    state: State

    def log_message(self, *a):  # keep test output quiet; bodies may hold personal data
        pass

    def _send(self, code, body=b"", ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _route(self):
        u = urlsplit(self.path)
        fault = parse_qs(u.query).get("fault", [""])[0]
        return u.path, fault

    def do_GET(self):
        path, _ = self._route()
        if path == "/submissions":
            with self.state.lock:
                return self._send(200, list(self.state.submissions))
        m = re.fullmatch(r"/([a-z])/poll", path)
        if m:
            return self._send(200, {})
        m = re.fullmatch(r"/([a-z])(/.*)?", path)
        if not m:
            return self._send(404, {"error": "not found"})
        rel = (m.group(2) or "/").lstrip("/") or "index.html"
        if path == f"/{m.group(1)}":
            self.send_response(301)
            self.send_header("Location", f"/{m.group(1)}/")
            self.send_header("Content-Length", "0")
            return self.end_headers()
        folder = (ROOT / m.group(1)).resolve()
        target = (folder / rel).resolve()
        if not target.is_relative_to(folder) or not target.is_file():
            return self._send(404, {"error": "not found"})
        self._send(200, target.read_bytes(), TYPES.get(target.suffix, "application/octet-stream"))

    def _body(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        ctype = self.headers.get("Content-Type", "")
        if ctype.startswith("multipart/"):
            msg = BytesParser(policy=policy.default).parsebytes(
                b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + raw)
            fields, files = {}, []
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                fname = part.get_filename()
                if fname is not None:
                    if fname:
                        files.append(fname)
                else:
                    fields[name] = part.get_content()
            return fields, files
        data = json.loads(raw or b"{}")
        return data, []

    def do_POST(self):
        path, fault = self._route()
        m = re.fullmatch(r"/([a-z])/(submit|upload)", path)
        if not m:
            return self._send(404, {"error": "not found"})
        form, action = m.groups()
        if fault == "slow":
            time.sleep(2)
        try:
            fields, files = self._body()
        except Exception:
            return self._send(400, {"error": "bad request"})
        if action == "upload":
            if fault == "upload_fail":
                return self._send(500, {"error": "upload failed"})
            return self._send(200, {"name": files[0] if files else ""})
        if fault == "session_expired":
            return self._send(401, {"error": "session expired"})
        with self.state.lock:
            self.state.submissions.append({"form": form, "fields": fields, "files": files})
            number = str(100000 + len(self.state.submissions))
        self._send(200, {} if fault == "no_confirmation" else {"confirmation": number})


class Servers:
    def __init__(self, port, second_port):
        self.state = State()
        handler = type("H", (Handler,), {"state": self.state})
        self._servers = [ThreadingHTTPServer(("127.0.0.1", p), handler) for p in (port, second_port)]
        self._servers[0].daemon_threads = self._servers[1].daemon_threads = True
        self.url = f"http://127.0.0.1:{port}"
        self.second_url = f"http://localhost:{second_port}"
        for s in self._servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def reset(self):
        self.state.reset()

    def stop(self):
        for s in self._servers:
            s.shutdown()
            s.server_close()


def start_servers(port=8765, second_port=8766):
    return Servers(port, second_port)


if __name__ == "__main__":
    s = start_servers()
    print(s.url, s.second_url)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        s.stop()
