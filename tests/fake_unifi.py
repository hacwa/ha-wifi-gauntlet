"""A stand-in for the UniFi Network Integration API, for tests only."""
import json, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SITE = "11111111-1111-4111-8111-111111111111"
BASE = "/proxy/network/integration/v1/sites"


class Fake:
    def __init__(self):
        self.down = False
        self.actions = []
        self.away = set()  # client ids that have left the WiFi
        self.clients = {}
        for n, kind in ((1, "GUEST"), (2, "GUEST"), (3, "GUEST"), (9, "DEFAULT")):
            cid = f"22222222-2222-4222-8222-00000000000{n}"
            access = {"type": kind}
            if kind == "GUEST":
                access["authorized"] = False
            self.clients[cid] = {"id": cid, "name": f"Phone {n}", "type": "WIRELESS",
                                 "macAddress": f"02:00:00:00:00:0{n}", "ipAddress": "10.9.0.%d" % n,
                                 "access": access}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def out(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code); self.send_header("Content-Length", str(len(raw)))
                self.end_headers(); self.wfile.write(raw)

            def gate(self):
                if self.headers.get("X-API-KEY") != "test-key":
                    self.out(401, {"message": "no"}); return False
                if fake.down:
                    self.out(500, {"message": "down"}); return False
                return True

            def do_GET(self):
                if not self.gate(): return
                url = urllib.parse.urlsplit(self.path)
                q = dict(urllib.parse.parse_qsl(url.query))
                if url.path == BASE:
                    return self.out(200, {"data": [{"id": SITE, "internalReference": "default", "name": "Default"}]})
                rest = url.path.removeprefix(f"{BASE}/{SITE}/clients").strip("/")
                if rest:
                    return self.out(200, fake.clients[rest])
                f = q.get("filter", "")
                if f.startswith("macAddress.eq('"):
                    rows = [c for c in fake.clients.values() if c["macAddress"] == f[15:-2]]
                elif f == "access.type.eq('GUEST')":
                    rows = [c for c in fake.clients.values() if c["access"]["type"] == "GUEST"]
                else:
                    return self.out(400, {"message": "bad filter " + f})
                rows = [c for c in rows if c["id"] not in fake.away]
                start = int(q.get("offset", 0))
                self.out(200, {"data": rows[start:start + 2], "totalCount": len(rows)})

            def do_POST(self):
                if not self.gate(): return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                client = fake.clients[self.path.split("/")[-2]]
                if client["id"] in fake.away:
                    return self.out(404, {"message": "not connected"})
                fake.actions.append((client["macAddress"], body))
                if body["action"] == "AUTHORIZE_GUEST_ACCESS":
                    grant = {"authorizedAt": "2026-12-27T14:00:00Z", "expiresAt": "2030-01-01T10:00:00Z", "authorizationMethod": "API"}
                    client["access"].update(authorized=True, authorization=grant)
                    self.out(200, {"action": body["action"], "grantedAuthorization": grant})
                else:
                    client["access"].update(authorized=False); client["access"].pop("authorization", None)
                    self.out(200, {"action": body["action"]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
