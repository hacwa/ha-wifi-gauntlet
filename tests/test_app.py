import json, os, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path[:0] = [str(ROOT), str(ROOT.parent / "wifi_gauntlet")]
os.environ.update(GAUNTLET_DATA=tempfile.mkdtemp(), GAUNTLET_MIN_TRIAL_SECONDS="0")
import app
from fake_unifi import Fake

QUESTIONS = [{"question": "Colour of the kettle?", "answers": "Red, crimson"},
             {"question": "Name on the bookshelf?", "answers": "The Badger"}]


def solve(game, run):
    """Answer the current stage correctly, using what only the server knows."""
    kind, secret = run.stage["kind"], run.secret
    if kind == "house": return QUESTIONS[secret]["answers"].split(",")[0].upper()
    if kind == "code": return game.code()
    if kind == "lights":
        size, cells = secret
        for mask in range(1 << size * size):
            taps = [i for i in range(size * size) if mask >> i & 1]
            if app.check_lights(secret, taps): return taps
    return secret


class Base(unittest.TestCase):
    options = {}

    def setUp(self):
        for f in app.DATA.glob("*"): f.unlink()
        self.fake = Fake()
        self.cfg = app.Config({"unifi_url": self.fake.url, "unifi_api_key": "test-key",
                               "house_questions": QUESTIONS, **self.options})
        self.game = app.Game(self.cfg, app.UniFi(self.cfg))
        self.servers = [app.Server(("127.0.0.1", 0), h, self.game) for h in (app.GuestHandler, app.AdminHandler)]
        for s in self.servers: threading.Thread(target=s.serve_forever, daemon=True).start()
        self.guest, self.admin = (f"http://127.0.0.1:{s.server_port}" for s in self.servers)
        app.ADMIN_ALLOWED.add("127.0.0.1")

    def tearDown(self):
        for s in self.servers + [self.fake.server]: s.shutdown(); s.server_close()

    def post(self, path, body, base=None, kind="application/json"):
        req = urllib.request.Request((base or self.guest) + path, json.dumps(body).encode(), {"Content-Type": kind})
        try:
            with urllib.request.urlopen(req) as r: return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e: return e.code, json.loads(e.read())

    def join(self, n=1): return self.post("/api/hello", {"mac": f"02:00:00:00:00:0{n}"})[1]

    def move(self, token, value=None, prefix="/api/", base=None):
        run = self.game.runs[token]
        return self.post(prefix + "answer", {"token": token, "stage": run.stage["id"],
                         "answer": solve(self.game, run) if value is None else value}, base)[1]

    def play(self, level, n=1):
        token = self.join(n)["token"]
        view = self.post("/api/start", {"token": token, "level": level})[1]
        while view["status"] == "playing": view = self.move(token)
        return view


class Play(Base):
    def test_each_level_grants_its_minutes(self):
        for n, (level, minutes) in enumerate((("dialup", 120), ("broadband", 1440), ("fibre", 4320)), 1):
            view = self.play(level, n)
            self.assertEqual(view["status"], "online")
            self.assertEqual(self.fake.actions[-1], (f"02:00:00:00:00:0{n}",
                             {"action": "AUTHORIZE_GUEST_ACCESS", "timeLimitMinutes": minutes}))

    def test_always_ends_with_proof(self):
        token = self.join()["token"]
        self.post("/api/start", {"token": token, "level": "fibre"})
        plan = self.game.runs[token].plan
        self.assertEqual(sorted(plan[:4]), sorted(app.TRIALS)); self.assertEqual(plan[4:], ["house", "house"])

    def test_secrets_never_reach_browser(self):
        token = self.join()["token"]
        view = self.post("/api/start", {"token": token, "level": "dialup"})[1]
        while view["stage"]["kind"] != "house": view = self.move(token)
        self.assertEqual(set(view["stage"]["data"]), {"question"})
        self.assertNotIn("crimson", json.dumps(view).lower())

    def test_wrong_answers_lock_out_then_double(self):
        token = self.join()["token"]
        for expected in (60, 120):
            self.post("/api/start", {"token": token, "level": "dialup"})
            for _ in range(3): view = self.move(token, "nope")
            self.assertEqual(view["status"], "lobby"); self.assertAlmostEqual(view["lockedFor"], expected, delta=2)
            self.assertEqual(self.post("/api/start", {"token": token, "level": "dialup"})[1]["status"], "lobby")
            key = self.game._lock_key(self.game.runs[token]); self.game.lockouts[key] = (time.time() - 1, self.game.lockouts[key][1])
        self.assertEqual(self.fake.actions, [])

    def test_stale_or_junk_answers(self):
        token = self.join()["token"]
        self.post("/api/start", {"token": token, "level": "fibre"})
        view = self.post("/api/answer", {"token": token, "stage": "old", "answer": 1})[1]
        self.assertEqual((view["lives"], view["verdict"]), (3, None))
        for junk in (None, {}, [None], [[1]], "x" * 3000, -1, True, [99], 1e9):
            code, view = self.post("/api/answer", {"token": token, "stage": self.game.runs[token].stage and self.game.runs[token].stage["id"], "answer": junk})
            self.assertEqual(code, 200)
        self.assertEqual(self.fake.actions, [])

    def test_win_survives_unifi_outage(self):
        token = self.join()["token"]
        self.post("/api/start", {"token": token, "level": "dialup"})
        while self.game.runs[token].index < 2: self.move(token)
        self.fake.down = True
        self.assertEqual(self.move(token)["status"], "earned")
        self.assertEqual(self.post("/api/hello", {"mac": "02:00:00:00:00:01"})[0], 503)
        self.fake.down = False
        self.assertEqual(self.post("/api/claim", {"token": token})[1]["status"], "online")

    def test_reload_resumes_and_expiry_returns_to_lobby(self):
        token = self.join()["token"]
        stage = self.post("/api/start", {"token": token, "level": "dialup"})[1]["stage"]
        self.assertEqual(self.join()["stage"], stage)
        self.play("dialup", 2)
        self.assertEqual(self.join(2)["status"], "online")
        for c in self.fake.clients.values(): c["access"]["authorized"] = False
        self.assertEqual(self.join(2)["status"], "lobby")

    def test_who_is_refused(self):
        self.assertIn("normal WiFi", self.join(9)["error"])
        for mac in ("", None, "x", "02:00:00:00:00:01') or ('1"): self.assertEqual(self.post("/api/hello", {"mac": mac})[0], 400)
        self.assertEqual(self.post("/api/start", {"token": "nope"})[0], 400)
        self.assertEqual(self.post("/api/hello", {"mac": "02:00:00:00:00:01"}, kind="text/plain")[0], 400)

    def test_scores(self):
        view = self.play("dialup")
        view = self.post("/api/sign", {"token": view["token"], "initials": "a<b9z"})[1]
        self.assertEqual(view["best"][0]["initials"], "AB9")

    def test_admin(self):
        self.play("dialup")
        status = json.loads(urllib.request.urlopen(self.admin + "/api/status").read())
        self.assertEqual((status["unifi"], len(status["guests"]), len(status["wins"])), (True, 1, 1))
        self.assertNotIn("test-key", json.dumps(status))
        self.assertEqual(self.post("/api/kick", {"id": status["guests"][0]["id"]}, self.admin)[0], 200)
        self.assertEqual(self.fake.actions[-1][1]["action"], "UNAUTHORIZE_GUEST_ACCESS")
        app.ADMIN_ALLOWED.discard("127.0.0.1")
        with self.assertRaises(urllib.error.HTTPError): urllib.request.urlopen(self.admin + "/api/status")

    def test_guest_port_has_no_admin(self):
        for path in ("/api/status", "/poster", "/demo/hello"):
            with self.assertRaises(urllib.error.HTTPError): urllib.request.urlopen(self.guest + path)
        self.assertEqual(self.post("/demo/hello", {})[0], 404)
        self.assertEqual(self.post("/api/kick", {"id": "22222222-2222-4222-8222-000000000001"})[0], 400)

    def test_practice_never_grants(self):
        token = self.post("/demo/hello", {}, self.admin)[1]["token"]
        self.assertEqual(self.post("/api/start", {"token": token, "level": "dialup"})[0], 400)
        view = self.post("/demo/start", {"token": token, "level": "dialup"}, self.admin)[1]
        while view["status"] == "playing": view = self.move(token, prefix="/demo/", base=self.admin)
        self.assertEqual((view["status"], self.fake.actions), ("online", []))


class NoGate(Base):
    options = {"house_questions": []}
    def test_stays_shut(self):
        view = self.join(); self.assertFalse(view["ready"])
        self.assertEqual(self.post("/api/start", {"token": view["token"], "level": "dialup"})[0], 400)


class Extras(Base):
    options = {"rotating_code": True, "skip_phrase": "Gran is allowed", "speed_limit_mbps": 20}
    def test_code_is_the_gate(self):
        token = self.join()["token"]
        view = self.post("/api/start", {"token": token, "level": "dialup"})[1]
        while view["stage"]["kind"] != "code": view = self.move(token)
        self.assertEqual(self.move(token, "000000 x")["verdict"], False)
        self.assertEqual(self.move(token, self.game.code(-1))["status"], "online")
        self.assertEqual(self.fake.actions[-1][1]["rxRateLimitKbps"], 20000)
    def test_skip(self):
        token = self.join()["token"]
        view = self.post("/api/skip", {"token": token, "phrase": "wrong"})[1]
        self.assertEqual(view["verdict"], False); self.assertGreater(view["lockedFor"], 0)
        self.assertEqual(self.post("/api/skip", {"token": token, "phrase": "gran is allowed"})[0], 400)
        self.game.lockouts.clear()
        self.assertEqual(self.post("/api/skip", {"token": token, "phrase": "gran is allowed!"})[1]["status"], "online")


if __name__ == "__main__":
    unittest.main()
