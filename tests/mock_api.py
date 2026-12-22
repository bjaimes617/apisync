"""Mock API con autenticación token_login, paginación y esquema cambiante."""
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

STATE = {"version": 1}
TOKEN = "tok-123"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        u = urlparse(self.path)
        if u.path == "/auth/login":
            if body.get("user") == "admin" and body.get("pass") == "secreto":
                return self._send(200, {"data": {"token": TOKEN, "expires_in": 600}})
            return self._send(401, {"error": "bad login"})
        if u.path == "/_version":
            STATE["version"] = body["v"]
            return self._send(200, {"ok": True})
        self._send(404, {})

    def do_GET(self):
        u = urlparse(self.path)
        if self.headers.get("Authorization") != f"Bearer {TOKEN}":
            return self._send(401, {"error": "unauthorized"})
        q = parse_qs(u.query)
        if u.path == "/v1/clientes":
            page = int(q.get("page", ["1"])[0])
            size = int(q.get("per_page", ["2"])[0])
            allc = []
            for i in range(1, 6):
                c = {"id": i, "nombre": f"Cliente {i}", "activo": i % 2 == 0, "saldo": i * 10,
                     "direccion": {"ciudad": "Caracas", "zip": "1010"}, "tags": ["a", "b"]}
                if STATE["version"] >= 2:
                    c["email"] = f"c{i}@x.com"            # clave nueva
                    c["saldo"] = i * 10.5                  # int -> float
                    c["direccion"]["pais"] = {"codigo": "VE"}  # clave anidada nueva
                if STATE["version"] >= 3:
                    c["activo"] = "SI"                     # bool -> text
                allc.append(c)
            chunk = allc[(page - 1) * size: page * size]
            return self._send(200, {"data": {"items": chunk}, "meta": {"page": page, "desde": q.get("desde", [""])[0]}})
        self._send(404, {})


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", int(sys.argv[1]) if len(sys.argv) > 1 else 58080), H).serve_forever()
